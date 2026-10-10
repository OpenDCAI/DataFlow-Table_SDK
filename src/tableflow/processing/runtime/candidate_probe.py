"""Bounded execute-observe support for the active Processing model session."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
import shutil
import threading
import time
from copy import copy, deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from pathlib import Path
from typing import Any
from zipfile import ZipFile, BadZipFile
from xml.etree import ElementTree

import pandas as pd
from openpyxl import load_workbook
from openpyxl.formula import Tokenizer
from openpyxl.formula.translate import Translator
from openpyxl.utils.cell import get_column_letter, range_boundaries
from openpyxl.worksheet.formula import DataTableFormula

from ..sandbox.python_runner import run_solution_script
from .execution_events import dispatch_execution_event, normalize_execution_event
from .ooxml_preflight import validate_workbook_package
from .excel_recalculation import (
    _record_runtime_timing,
    calculation_pass_complete,
    find_microsoft_excel,
    inspect_recalculated_formula_values,
    recalculate_workbook_copies,
)
from .workbook_evidence_store import WorkbookEvidenceStore
from .formula_semantics import _formula_references, _split_reference
from .workbook_structure import structure_plan_from_script, relocate_cell_id, uses_workbook_api
from .program_adapter import scratch_manifest, copy_scratch_snapshot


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
_MISSING = object()


def _execution_seed_from_wrapper(script: str, name: str = "_EXECUTION_SEED") -> dict[str, Any] | None:
    """Read only the owner adapter's top-level literal snapshot ticket."""
    try:
        tree = ast.parse(script)
        for node in tree.body:
            if (isinstance(node, ast.Assign) and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id == name):
                value = ast.literal_eval(node.value)
                return value if isinstance(value, dict) else None
    except (SyntaxError, ValueError, TypeError):
        pass
    return None

# Upper bound on the Excel recalculation deadline, in seconds per workbook.
#
# Why a cap exists at all. `recalculate_workbook_copies` derives its per-workbook
# deadline from `self.timeout_sec`, and the Excel worker polls
# `excel.CalculationState` until that deadline before raising TimeoutError
# (excel_recalculation.py L1098-1109). A stalled workbook therefore burns the
# whole deadline and then fails.
#
# Evidence that the cap is free. Across runs/spreadsheetbench2/claude-sonnet-5,
# of 458 excel reservations 406 finished in under 60 s (median 17.3 s) while 36
# sat in a razor-thin 370-382 s band - exactly two workbooks x the 180 s deadline
# plus ~15 s of Excel startup, i.e. a deadline being burned rather than work
# being done. Nothing landed between 200 and 340 s. And those stalled calls end
# in `excel_recalculation_failed`, which reaches the model as
# `excel_recalculation_unknown:<file>:excel_recalculation_failed`
# (L4088-4091 above); that string occurs 21 times across sota-r2-20-a and
# sota-r2-retry5-a. So the long deadline buys a guaranteed failure, slowly.
# With the cap, the same failure surfaces at ~195 s, saving ~180 s per stalled
# call (~1.2 such calls per task).
#
# Why a constant here rather than the environment variable. The obvious knob is
# DF_PROCESSING_SDK_CANDIDATE_PROBE_TIMEOUT_SEC, but that variable is also read
# as `activity_limit`, the provider *stream idle* timeout
# (orchestrator.py L3249-3252). Lowering it to 90 would have cut an unrelated
# network deadline to 90 s, which is the same failure class previously fixed by
# raising DF_PROCESSING_SDK_PROVIDER_TIMEOUT_SEC to 1500. Capping here touches
# only the Excel recalculation call and leaves every other deadline alone.
_RECALCULATION_DEADLINE_CAP_SEC = 90


def _timed_candidate_call(stage, action):
    started = time.perf_counter()
    outcome = 'failed'
    try:
        value = action()
        outcome = 'completed'
        return value
    finally:
        _record_runtime_timing({'event': 'candidate_check', 'stage': stage,
            'seconds': time.perf_counter() - started, 'outcome': outcome,
            'measurement': 'inclusive_wall_seconds; nested_stages_not_additive'})


def _timed_candidate_check(function):
    @wraps(function)
    def measured(*args, **kwargs):
        return _timed_candidate_call(function.__name__, lambda: function(*args, **kwargs))
    return measured


def _plain_workbook_has_no_formulas(path: Path) -> bool:
    """Prove the narrow no-calculation case; uncertainty keeps Excel enabled."""
    if path.suffix.casefold() != ".xlsx":
        return False
    try:
        with ZipFile(path) as package:
            names = package.namelist()
            if any(n.startswith(("xl/pivot", "xl/charts/", "xl/externalLinks/", "xl/queryTables/"))
                   or n in {"xl/connections.xml", "xl/vbaProject.bin"} for n in names):
                return False
            parts = [n for n in names if n.startswith("xl/") and n.endswith(".xml")]
            if sum(package.getinfo(n).file_size for n in parts) > 32_000_000:
                return False
            for name in parts:
                with package.open(name) as stream:
                    for _, element in ElementTree.iterparse(stream, events=("end",)):
                        tag = element.tag.rsplit("}", 1)[-1].casefold()
                        if "formula" in tag or tag in {"f", "definedname"}:
                            return False
                        element.clear()
            return any(n.startswith("xl/worksheets/") for n in parts)
    except (OSError, BadZipFile, ElementTree.ParseError, KeyError):
        return False


def _is_linklike(path: Path) -> bool:
    """Inspect a path before ``resolve`` follows a symlink/junction."""

    if path.is_symlink():
        return True
    checker = getattr(path, "is_junction", None)
    return bool(checker()) if callable(checker) else False


def _execution_identity_from_event(
    event: Any,
    *,
    candidate_id: str = "",
    physical_execution_index: int | None = None,
) -> dict[str, Any]:
    """Build the private identity used to bind cleanup to one invocation.

    Identity is deliberately not a model-facing semantic field.  It prevents
    a late cleanup message from one worker/request from releasing another
    worker's physical-execution gate.
    """

    source = event if isinstance(event, dict) else {}
    evidence = source.get("cause_evidence")
    evidence = evidence if isinstance(evidence, dict) else {}
    return {
        "candidate_id": str(candidate_id or source.get("candidate_id") or ""),
        "physical_execution_index": physical_execution_index
        if isinstance(physical_execution_index, int)
        else source.get("physical_execution_index"),
        "request_id": str(
            source.get("request_id")
            or source.get("active_request_id")
            or evidence.get("request_id")
            or ""
        ),
        "method": str(
            source.get("method")
            or source.get("active_method")
            or evidence.get("method")
            or "execute_candidate"
        ),
    }


def _cleanup_owner(facts: dict[str, Any]) -> str:
    """Return the lifecycle owner explicitly recorded by the runtime."""

    for value in (
        facts.get("owner"),
        facts.get("retry_safety_owner"),
        (facts.get("child") or {}).get("owner")
        if isinstance(facts.get("child"), dict)
        else None,
        (facts.get("parent") or {}).get("owner")
        if isinstance(facts.get("parent"), dict)
        else None,
    ):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _cleanup_status_ok(value: Any, *, allow_not_needed: bool = False) -> bool:
    accepted = {"ok", "released", "stopped", True}
    if allow_not_needed:
        accepted.add("not_needed")
    return value in accepted


def _cleanup_evidence_complete(facts: dict[str, Any]) -> bool:
    """Require explicit process, workbook, COM, lock and mailbox evidence.

    A boolean ``complete`` supplied without the underlying lifecycle facts is
    not proof.  The owner can provide either the current nested service shape
    (child/parent) or the flat shape used by the lightweight runner.
    """

    if facts.get("complete") is not True or facts.get("safe_to_retry") is not True:
        return False
    errors = facts.get("errors")
    if errors not in (None, []) and bool(errors):
        return False
    child = facts.get("child")
    parent = facts.get("parent")
    if isinstance(child, dict) or isinstance(parent, dict):
        if not isinstance(child, dict) or not isinstance(parent, dict):
            return False
        if child.get("complete") is not True or child.get("safe_to_retry") is not True:
            return False
        if child.get("errors") not in (None, []) and bool(child.get("errors")):
            return False
        if parent.get("service_process_stopped") is not True:
            return False
        if parent.get("mailbox_removed") is not True:
            return False
        if parent.get("errors") not in (None, []) and bool(parent.get("errors")):
            return False
        return True
    required = (
        ("workbook_close", True),
        ("excel_quit", True),
        ("host_lock_release", True),
        ("com_uninitialize", False),
        ("service_process_stopped", False),
        ("mailbox_removed", False),
    )
    return all(
        _cleanup_status_ok(facts.get(key), allow_not_needed=allow_not_needed)
        for key, allow_not_needed in required
    )


def canonical_script_text(script: Any) -> str:
    """Normalize only transport-level differences for candidate identity.

    Raw bytes remain the integrity ticket.  This identity deliberately avoids
    AST rewriting or whitespace folding inside code because either can change
    Python semantics.
    """

    text = str(script or "")
    if text.startswith("\ufeff"):
        text = text[1:]
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + ("\n" if lines else "")


def script_identity_sha256(script: Any) -> str:
    return hashlib.sha256(canonical_script_text(script).encode("utf-8")).hexdigest()


def _resolve_sheet_identity(
    sheet_names: list[str] | tuple[str, ...],
    requested: Any,
) -> tuple[str | None, str]:
    """Resolve a workbook sheet without destroying its exact identifier.

    Resolution order is exact, then unique case-insensitive.  Worksheet names
    are object identities: leading/trailing whitespace is meaningful and is
    never silently removed to select another sheet.
    """

    names = [str(name) for name in sheet_names]
    if not isinstance(requested, str) or not requested.strip():
        return None, "invalid_type"
    raw = requested
    if raw in names:
        return raw, "exact"
    casefold_matches = [name for name in names if name.casefold() == raw.casefold()]
    if len(casefold_matches) == 1:
        return casefold_matches[0], "casefold_unique"
    if len(casefold_matches) > 1:
        return None, "ambiguous_casefold"
    return None, "not_found"


@dataclass
class CandidateProbeSession:
    workspace_root: Path
    probe_root: Path
    # The allowance is intentionally larger than the historical two/three
    # slots, while still bounded.  Nothing in the runtime requires all five
    # candidates to be executed.
    max_executions: int = 5
    timeout_sec: int = 180
    total_timeout_sec: int = 600
    public_task: str = ""
    excel_recalculation_mode: str = "off"
    excel_executable: str = ""
    # Candidate probes are an observation loop, not the final scoring pass.
    # ``auto`` performs the same bounded calculation/evidence pass as the
    # final workbook runtime.  The opt-in defer flag remains only as a
    # compatibility escape hatch for callers that explicitly accept unknown
    # calculated values; the orchestrator does not enable it. ``required`` is
    # always strict. Final benchmark execution is outside this session and
    # keeps its existing scoring/recalculation policy.
    defer_candidate_recalculation: bool = False
    executions: list[dict[str, Any]] = field(default_factory=list)
    # Physical invocations include infrastructure-interrupted runs.  Only a
    # completed logical candidate belongs in ``executions`` and consumes the
    # model's candidate budget.
    physical_executions: list[dict[str, Any]] = field(default_factory=list)
    inspection_records: list[dict[str, Any]] = field(default_factory=list)
    model_selected_candidate_id: str = ""
    recovery_selected_candidate_id: str = ""
    require_grounded_scope_confirmation: bool = False
    declared_preserve_ranges: list[dict[str, Any]] = field(default_factory=list)
    declared_preserve_issues: list[str] = field(default_factory=list)
    declared_write_targets: list[dict[str, Any]] = field(default_factory=list)
    declared_write_contract_complete: bool = False
    declared_write_contract_issues: list[str] = field(default_factory=list)
    declared_contract_warnings: list[str] = field(default_factory=list)
    declared_formula_error_targets: list[dict[str, Any]] = field(default_factory=list)
    declared_formula_error_target_issues: list[str] = field(default_factory=list)
    harness_write_hints: list[dict[str, Any]] = field(default_factory=list)
    harness_hint_decisions: list[dict[str, Any]] = field(default_factory=list)
    harness_hint_decision_issues: list[str] = field(default_factory=list)
    formula_frontiers: list[dict[str, Any]] = field(default_factory=list)
    _source_recalculation_cache: dict[str, dict[str, Any]] = field(
        default_factory=dict,
        repr=False,
    )
    _calculated_copies: dict[str, dict[str, str]] = field(default_factory=dict, init=False, repr=False)
    _recalculation_recovery_lock: Any = field(default_factory=threading.RLock, repr=False)
    workbook_evidence_store: WorkbookEvidenceStore = field(
        default_factory=WorkbookEvidenceStore,
        repr=False,
    )
    pending_control_event: dict[str, Any] = field(default_factory=dict, repr=False)
    # A valid model submission is a durable control event, not merely an
    # in-memory hint. The outer session owner consumes it and stops provider
    # generation; a restart can recover this exact candidate instead of asking
    # the model to emit another completion JSON or selecting a different one.
    pending_submission_event: dict[str, Any] = field(default_factory=dict, repr=False)
    submission_event: dict[str, Any] = field(default_factory=dict, repr=False)
    # ``run_python(mode="finish")`` records terminal intent before the
    # potentially long local program starts.  The provider stream can time
    # out while that program is still running; keeping this tiny intent record
    # lets the owner reconcile the exact candidate later without promoting an
    # arbitrary last artifact.
    terminal_intents: dict[str, dict[str, Any]] = field(
        default_factory=dict, repr=False
    )
    # A failed physical execution whose cleanup owner has not confirmed
    # release blocks the next physical run.  This is separate from
    # ``pending_control_event``: a model may still receive an actionable error,
    # but feedback alone must not authorize another process start.
    execution_gate: dict[str, Any] = field(default_factory=dict, repr=False)
    recovery_attempts: dict[str, int] = field(default_factory=dict, repr=False)
    # Optional enclosing-task monotonic deadline.  Investigations use this
    # read-only value to clip their own timeout; candidate execution keeps its
    # existing deadline path and semantics.  It is appended to preserve
    # positional compatibility for existing callers.
    task_deadline_monotonic: float | None = field(default=None, repr=False)
    # Private activity evidence for the response-stream watchdog. Never sent
    # to the model, and does not grant execution or retry permission.
    active_tool_calls: int = field(default=0, repr=False)
    # Each executed candidate receives an immutable copy of the model's
    # current declaration. Later model corrections create a new revision and
    # never rewrite the earlier candidate's historical facts.
    contract_revision: int = field(default=0, repr=False)
    active_contract_snapshot: dict[str, Any] = field(
        default_factory=dict,
        repr=False,
    )

    def __post_init__(self) -> None:
        mode = str(self.excel_recalculation_mode or "off").strip().casefold()
        self.excel_recalculation_mode = mode if mode in {"off", "auto", "required"} else "off"
        self.defer_candidate_recalculation = bool(self.defer_candidate_recalculation)
        self.formula_frontiers = _ground_formula_frontiers(self.workspace_root)
        recovery_path = self.probe_root / "recovery-state.json"
        try:
            payload = json.loads(recovery_path.read_text(encoding="utf-8"))
            attempts = payload.get("attempts") if isinstance(payload, dict) else None
            if isinstance(attempts, dict):
                self.recovery_attempts = {
                    str(key): int(value) for key, value in attempts.items()
                    if isinstance(value, int) and value >= 0
                }
        except (OSError, ValueError, json.JSONDecodeError):
            pass

        submission_path = self.probe_root / "submission-event.json"
        try:
            payload = json.loads(submission_path.read_text(encoding="utf-8"))
            event = payload.get("event") if isinstance(payload, dict) else None
            if isinstance(event, dict) and event.get("status") in {"ready", "consumed"}:
                self.submission_event = dict(event)
                if event.get("status") == "ready":
                    self.pending_submission_event = dict(event)
                candidate_id = str(event.get("candidate_id") or "")
                if candidate_id:
                    self.model_selected_candidate_id = candidate_id
        except (OSError, ValueError, json.JSONDecodeError):
            pass

        terminal_intent_path = self.probe_root / "terminal-intents.json"
        try:
            payload = json.loads(terminal_intent_path.read_text(encoding="utf-8"))
            intents = payload.get("intents") if isinstance(payload, dict) else None
            if isinstance(intents, dict):
                self.terminal_intents = {
                    str(key): dict(value)
                    for key, value in intents.items()
                    if isinstance(value, dict) and str(key).strip()
                }
        except (OSError, ValueError, json.JSONDecodeError):
            pass

        # A provider interruption may restart the owner after the local
        # candidate process has already written its durable observation.  The
        # terminal-intent file is the allow-list: restore only those exact
        # candidates, never every arbitrary artifact found under the probe
        # root.  This keeps process-restart recovery as narrow as the
        # same-process reconciliation path and preserves the explicit-finish
        # submission boundary.
        if not self.executions:
            for candidate_id, intent in self.terminal_intents.items():
                if not isinstance(intent, dict) or not candidate_id:
                    continue
                raw_probe_dir = str(intent.get("probe_dir") or "")
                if not raw_probe_dir:
                    continue
                candidate_path = Path(raw_probe_dir) / "candidate.json"
                try:
                    resolved_probe = candidate_path.parent.resolve()
                    resolved_root = self.probe_root.resolve()
                    if resolved_root not in resolved_probe.parents:
                        continue
                    if candidate_path.is_symlink() or not candidate_path.is_file():
                        continue
                    candidate = json.loads(candidate_path.read_text(encoding="utf-8"))
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                if not isinstance(candidate, dict):
                    continue
                if str(candidate.get("candidate_id") or "") != str(candidate_id):
                    continue
                self.executions.append(candidate)

        self._refresh_active_contract_snapshot()
        gate_path = self.probe_root / "execution-gate.json"
        try:
            payload = json.loads(gate_path.read_text(encoding="utf-8"))
            gate = payload.get("gate") if isinstance(payload, dict) else None
            if isinstance(gate, dict) and gate.get("status") == "blocked":
                self.execution_gate = {
                    key: gate.get(key)
                    for key in (
                        "status", "reason", "candidate_id", "dispatch_decision",
                        "safe_to_retry", "owner", "execution_identity",
                        "execution_event",
                    )
                    if key in gate
                }
        except (OSError, ValueError, json.JSONDecodeError):
            pass

    def _consume_local_recovery(self, action_id: str) -> bool:
        """Persist one recovery allowance for this exact logical action."""

        if self.recovery_attempts.get(action_id, 0) >= 1:
            return False
        self.recovery_attempts[action_id] = self.recovery_attempts.get(action_id, 0) + 1
        self.probe_root.mkdir(parents=True, exist_ok=True)
        path = self.probe_root / "recovery-state.json"
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(
            json.dumps({"schema_version": "tableflow.processing.recovery-state.v1", "attempts": self.recovery_attempts}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        temporary.replace(path)
        return True

    def _persist_execution_gate(self) -> None:
        path = self.probe_root / "execution-gate.json"
        self.probe_root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(
            json.dumps(
                {
                    "schema_version": "tableflow.processing.execution-gate.v1",
                    "gate": dict(self.execution_gate),
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        temporary.replace(path)

    def _persist_submission_event(self) -> None:
        path = self.probe_root / "submission-event.json"
        self.probe_root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(
            json.dumps(
                {
                    "schema_version": "tableflow.processing.submission-event.v1",
                    "event": dict(self.submission_event),
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        temporary.replace(path)

    def _persist_terminal_intents(self) -> None:
        path = self.probe_root / "terminal-intents.json"
        self.probe_root.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_text(
            json.dumps(
                {
                    "schema_version": "tableflow.processing.terminal-intents.v1",
                    "intents": dict(self.terminal_intents),
                },
                ensure_ascii=False,
                indent=2,
                default=str,
            ),
            encoding="utf-8",
        )
        temporary.replace(path)

    def record_terminal_intent(
        self,
        candidate_id: str,
        *,
        source: str,
        script_sha256: str,
        script_identity_sha256: str,
        probe_dir: Path,
        model_program_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Persist an explicit finish request before local execution begins."""

        wanted = str(candidate_id or "").strip()
        if not wanted:
            return {"recorded": False, "reason": "missing_candidate_id"}
        existing = self.terminal_intents.get(wanted)
        if isinstance(existing, dict) and existing.get("status") in {
            "requested",
            "reconciled",
        }:
            return dict(existing)
        event = {
            "schema_version": "tableflow.processing.terminal-intent.v1",
            "status": "requested",
            "source": str(source or "model.finish"),
            "candidate_id": wanted,
            "script_sha256": str(script_sha256 or ""),
            "script_identity_sha256": str(script_identity_sha256 or ""),
            "probe_dir": str(probe_dir),
            "model_program_sha256": model_program_sha256,
            "requested_at": datetime.now(timezone.utc).isoformat(),
        }
        self.terminal_intents[wanted] = event
        self._persist_terminal_intents()
        return dict(event)

    def reconcile_terminal_intents(self) -> list[dict[str, Any]]:
        """Promote only verified candidates that had an explicit finish intent.

        This is deliberately narrower than ordinary artifact recovery: edit
        candidates, plain scripts, and normal provider endings never enter this
        path.  A finish intent is the model's own terminal action; the method
        only completes its durable publication after execution evidence exists.
        """

        reconciled: list[dict[str, Any]] = []
        changed = False
        for candidate_id, intent in list(self.terminal_intents.items()):
            if not isinstance(intent, dict) or intent.get("status") != "requested":
                continue
            item = next(
                (
                    candidate
                    for candidate in self.executions
                    if str(candidate.get("candidate_id") or "") == str(candidate_id)
                ),
                None,
            )
            if not isinstance(item, dict):
                continue
            if intent.get("script_sha256") != item.get("script_sha256"):
                continue
            if intent.get("model_program_sha256"):
                if intent["model_program_sha256"] != item.get("model_program_sha256"):
                    continue
            elif Path(str(intent.get("probe_dir") or "")).resolve() != Path(str(item.get("probe_dir") or "")).resolve():
                # Legacy intents have only a wrapper ticket. Their original
                # physical execution is the remaining unambiguous binding.
                continue
            if not item.get("execution_verified") or not item.get("artifact_usable"):
                continue
            submission = self.candidate_submission(str(candidate_id))
            if not submission.get("valid"):
                continue
            event = self.record_submission_event(
                str(candidate_id),
                source="run_python.finish.recovered_after_provider_interrupt",
            )
            if not event.get("valid"):
                continue
            intent = dict(intent)
            intent.update(
                {
                    "status": "reconciled",
                    "reconciled_at": datetime.now(timezone.utc).isoformat(),
                    "submission_source": "run_python.finish",
                }
            )
            self.terminal_intents[str(candidate_id)] = intent
            reconciled.append(dict(event))
            changed = True
        if changed:
            self._persist_terminal_intents()
        return reconciled

    def _block_physical_execution(
        self,
        event: dict[str, Any],
        *,
        candidate_id: str = "",
        dispatch_decision: str = "",
        execution_identity: dict[str, Any] | None = None,
    ) -> None:
        """Persist a cleanup gate before any model revision can execute."""

        evidence = event.get("cause_evidence") if isinstance(event, dict) else {}
        evidence = evidence if isinstance(evidence, dict) else {}
        identity = execution_identity or _execution_identity_from_event(
            event,
            candidate_id=candidate_id,
        )
        self.execution_gate = {
            "status": "blocked",
            "reason": "retry_safety_unconfirmed",
            "candidate_id": str(candidate_id or ""),
            "dispatch_decision": str(dispatch_decision or ""),
            "safe_to_retry": event.get("safe_to_retry"),
            "owner": str(evidence.get("retry_safety_owner") or ""),
            "execution_identity": dict(identity),
            # Keep the model-actionable failure available after a restart. It
            # is factual execution evidence, not permission to execute.
            "execution_event": dict(event),
        }
        self._persist_execution_gate()

    def confirm_execution_cleanup(
        self,
        owner_cleanup: Any,
        *,
        execution_identity: Any = None,
    ) -> dict[str, Any]:
        """Release the physical-execution gate using runtime owner facts.

        This method is for the service/runner lifecycle, not a model-facing
        tool.  ``complete`` must be explicitly true; false or unknown keeps
        the gate closed.  It does not alter the failed candidate or its error.
        """

        if not self.execution_gate:
            return {"released": True, "reason": "no_execution_gate"}
        facts = owner_cleanup if isinstance(owner_cleanup, dict) else {}
        expected_owner = str(self.execution_gate.get("owner") or "")
        actual_owner = _cleanup_owner(facts)
        if not expected_owner or actual_owner != expected_owner:
            self.execution_gate["safe_to_retry"] = False
            self._persist_execution_gate()
            return {
                "released": False,
                "reason": "cleanup_owner_mismatch",
                "expected_owner": expected_owner,
                "actual_owner": actual_owner,
            }

        expected_identity = self.execution_gate.get("execution_identity")
        expected_identity = expected_identity if isinstance(expected_identity, dict) else {}
        supplied_identity = execution_identity
        if not isinstance(supplied_identity, dict):
            supplied_identity = facts.get("execution_identity")
        supplied_identity = supplied_identity if isinstance(supplied_identity, dict) else {}
        # Candidate and physical ordinal are mandatory.  Request/method are
        # compared whenever the gate recorded them; old gates without an
        # identity are intentionally not releasable.
        identity_keys = ("candidate_id", "physical_execution_index", "request_id", "method")
        for key in identity_keys:
            expected = expected_identity.get(key)
            if expected in (None, ""):
                if key in {"candidate_id", "physical_execution_index"}:
                    self.execution_gate["safe_to_retry"] = False
                    self._persist_execution_gate()
                    return {
                        "released": False,
                        "reason": "cleanup_identity_missing",
                        "field": key,
                    }
                continue
            actual = supplied_identity.get(key)
            if actual in (None, "") or str(actual) != str(expected):
                self.execution_gate["safe_to_retry"] = False
                self._persist_execution_gate()
                return {
                    "released": False,
                    "reason": "cleanup_identity_mismatch",
                    "field": key,
                    "expected": str(expected),
                    "actual": str(actual or ""),
                }

        if not _cleanup_evidence_complete(facts):
            complete = facts.get("complete")
            self.execution_gate["safe_to_retry"] = False if complete is False else None
            self._persist_execution_gate()
            return {
                "released": False,
                "reason": "cleanup_evidence_incomplete",
                "safe_to_retry": self.execution_gate["safe_to_retry"],
            }

        self.execution_gate = {}
        self._persist_execution_gate()
        return {"released": True, "reason": "owner_cleanup_confirmed"}

    def record_physical_execution_event(
        self,
        event: Any,
        *,
        action: str = "direct_final_script",
        candidate_id: str = "final_script",
        source: str = "outer_runner",
        execution_evidence: Any = None,
    ) -> dict[str, Any]:
        """Record one non-candidate physical invocation on the shared gate.

        ``final_script`` and other outer-runner actions do not consume the
        candidate allowance, but they still start the same kind of local
        process/Excel lifecycle.  Recording them here makes a later repair or
        resumed runner observe the durable cleanup gate instead of silently
        opening a second worker.  A blocked pre-execution guard has no physical
        invocation and is deliberately ignored.
        """

        normalized = normalize_execution_event(event)
        effects = normalized.get("effects") or {}
        script_effect = str(effects.get("script") or "unknown")
        physical_started = bool(
            normalized.get("physical_execution_started") is True
            or script_effect not in {"none", "not_started"}
        )
        if not physical_started:
            return {
                "recorded": False,
                "reason": "physical_execution_not_started",
                "dispatch_decision": dispatch_execution_event(normalized),
                "execution_gate": dict(self.execution_gate),
            }

        physical_index = len(self.physical_executions) + 1
        identity = _execution_identity_from_event(
            normalized,
            candidate_id=str(candidate_id or "final_script"),
            physical_execution_index=physical_index,
        )
        dispatch_decision = dispatch_execution_event(normalized)

        # The process runner may keep owner cleanup in its private evidence
        # sidecar rather than copying it into the public event.  Use only that
        # bounded lifecycle object; never persist paths or raw stderr here.
        owner_cleanup = normalized.get("owner_cleanup")
        if not isinstance(owner_cleanup, dict):
            private = execution_evidence if isinstance(execution_evidence, dict) else {}
            owner_cleanup = private.get("owner_cleanup")
        if (
            normalized.get("state") in {"failed", "interrupted"}
            and normalized.get("safe_to_retry") is not True
        ):
            self._block_physical_execution(
                normalized,
                candidate_id=str(candidate_id or "final_script"),
                dispatch_decision=dispatch_decision,
                execution_identity=identity,
            )
            if isinstance(owner_cleanup, dict):
                self.confirm_execution_cleanup(
                    owner_cleanup,
                    execution_identity=identity,
                )

        self.physical_executions.append(
            {
                "physical_execution_index": physical_index,
                "candidate_id": str(candidate_id or "final_script"),
                "action": str(action or "physical_execution"),
                "source": str(source or "outer_runner"),
                "execution_identity": dict(identity),
                "execution_event": dict(normalized),
                "logical_candidate_consumed": False,
                "dispatch_decision": dispatch_decision,
            }
        )
        return {
            "recorded": True,
            "physical_execution_index": physical_index,
            "execution_identity": dict(identity),
            "dispatch_decision": dispatch_decision,
            "execution_gate": dict(self.execution_gate),
        }

    def configure_harness_write_hints(self, hints: Any) -> None:
        """Ground public-profile locators as advisory scope evidence.

        Hints are neither task semantics nor mandatory writes.  They remain
        searchable evidence and never acquire submission authority.
        """

        self.harness_write_hints = _ground_harness_write_hints(
            self.workspace_root,
            hints,
        )
        # Hints are locator evidence for future candidates. A later profile
        # refresh must not retroactively rewrite an immutable candidate.
        self._refresh_active_contract_snapshot()

    def record_sheet_inspection(
        self,
        *,
        workbook: str,
        sheet: str,
        returned_range: str,
        candidate_id: str = "",
    ) -> dict[str, Any] | None:
        """Record exact workbook coverage returned to the active model session.

        This ledger records only tool provenance. It does not infer whether the
        inspected range is the business target. Scope-risk confirmation can
        later cite this coverage instead of proving itself with a rewritten
        declaration.
        """

        workbook_version = str(candidate_id or "").strip() or "input"
        if workbook_version == "input":
            record = _ground_inspection_record(
                self.workspace_root,
                workbook=workbook,
                sheet=sheet,
                coordinate=returned_range,
            )
        else:
            artifact, error = self.resolve_candidate_artifact(
                workbook_version,
                Path(str(workbook or "")).name,
            )
            record = (
                _trusted_inspection_record(
                    workbook=artifact.name,
                    sheet=sheet,
                    coordinate=returned_range,
                )
                if artifact is not None and not error
                else None
            )
        if record is None:
            return None
        record["workbook_version"] = workbook_version
        key = (
            workbook_version.casefold(),
            str(record.get("workbook") or "").casefold(),
            str(record.get("sheet") or "").casefold(),
            str(record.get("range") or "").casefold(),
        )
        existing = next(
            (
                item
                for item in self.inspection_records
                if (
                    str(item.get("workbook_version") or "input").casefold(),
                    str(item.get("workbook") or "").casefold(),
                    str(item.get("sheet") or "").casefold(),
                    str(item.get("range") or "").casefold(),
                )
                == key
            ),
            None,
        )
        if existing is not None:
            return _public_range_record(existing)
        record["range_handle"] = f"range_{len(self.inspection_records) + 1}"
        self.inspection_records.append(record)
        return _public_range_record(record)

    def script_for_candidate(self, candidate_id: str) -> tuple[str, str] | None:
        """Return an integrity-checked private replay script for one candidate."""

        wanted = str(candidate_id or "").strip()
        item = next(
            (
                candidate
                for candidate in self.executions
                if str(candidate.get("candidate_id") or "") == wanted
            ),
            None,
        )
        if item is None:
            return None
        probe_root_raw = self.probe_root
        probe_dir_raw = Path(str(item.get("probe_dir") or ""))
        if _is_linklike(probe_root_raw) or _is_linklike(probe_dir_raw):
            return None
        probe_root = probe_root_raw.resolve()
        probe_dir = probe_dir_raw.resolve()
        if probe_root not in probe_dir.parents:
            return None
        script_path_raw = probe_dir / "c.py"
        if _is_linklike(script_path_raw):
            return None
        script_path = script_path_raw.resolve()
        if probe_dir not in script_path.parents or not script_path.is_file():
            return None
        try:
            raw_script = script_path.read_bytes()
            script = raw_script.decode("utf-8")
        except (OSError, UnicodeDecodeError):
            return None
        if hashlib.sha256(raw_script).hexdigest() != item.get("script_sha256"):
            return None
        source_path = probe_dir / "model_program.py"
        source_ticket = item.get("model_program_sha256")
        if source_ticket or source_path.exists():
            if _is_linklike(source_path) or not source_path.is_file():
                return None
            try:
                source_bytes = source_path.read_bytes()
                if source_ticket:
                    if hashlib.sha256(source_bytes).hexdigest() != source_ticket:
                        return None
                elif script_identity_sha256(source_bytes.decode("utf-8")) != item.get("source_script_identity_sha256"):
                    # Older ledgers carry an AST ticket, not a byte ticket.
                    return None
            except (OSError, UnicodeDecodeError):
                return None
        seed = item.get("execution_seed")
        if seed:
            # A partial edit is replayable only with its exact private snapshot.
            # Never reinterpret a missing snapshot as a full original-input run.
            if (not isinstance(seed, dict) or not isinstance(seed.get("artifacts"), list)
                    or not 1 <= len(seed["artifacts"]) <= 8
                    or _execution_seed_from_wrapper(script) != seed):
                return None
            seed_dir = probe_dir / ".s"
            if _is_linklike(seed_dir) or not seed_dir.is_dir():
                return None
            for artifact in seed.get("artifacts", []):
                if (not isinstance(artifact, dict) or not isinstance(artifact.get("name"), str)
                        or not artifact["name"] or artifact["name"] in {".", ".."}
                        or any(c in artifact["name"] for c in ("/", "\\", ":", "\x00"))
                        or not isinstance(artifact.get("sha256"), str)):
                    return None
                path = seed_dir / artifact["name"]
                if _is_linklike(path) or not path.is_file():
                    return None
                try:
                    with path.open("rb") as stream:
                        if hashlib.file_digest(stream, "sha256").hexdigest() != artifact["sha256"]:
                            return None
                except OSError:
                    return None
        scratch_seed = item.get('scratch_seed')
        if scratch_seed is not None:
            try:
                if (_execution_seed_from_wrapper(script, '_SCRATCH_SEED') != scratch_seed
                        or scratch_manifest(probe_dir / '.w') != scratch_seed):
                    return None
            except (OSError, ValueError):
                return None
        return script, str(item.get("candidate_id") or "")

    def candidate_submission(self, candidate_id: str) -> dict[str, Any]:
        """Validate and describe an already executed candidate for publication.

        This is intentionally stricter than ``script_for_candidate``.  A
        readable ``c.py`` is not proof that the candidate produced the files
        the model observed.  Publication requires a session-local candidate,
        an unchanged script, successful execution evidence, and a complete
        set of readable artifacts whose bytes still match the observation.
        Paths and digests stay private to the runner; the model receives only
        the candidate handle and public receipt facts.
        """

        wanted = str(candidate_id or "").strip()
        item = next(
            (
                candidate
                for candidate in self.executions
                if str(candidate.get("candidate_id") or "") == wanted
            ),
            None,
        )
        if item is None:
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "unknown_candidate_id",
            }

        script = self.script_for_candidate(wanted)
        if script is None:
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_script_identity_changed_or_missing",
            }
        if str(item.get("input_version") or "input") != "input":
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_input_version_not_public_input",
            }
        if not _execution_verified(item):
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_execution_evidence_missing_or_failed",
            }
        if _required_excel_recalculation_unknown(item):
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "required_excel_recalculation_unknown",
            }

        probe_root_raw = self.probe_root
        probe_dir_raw = Path(str(item.get("probe_dir") or ""))
        if _is_linklike(probe_root_raw) or _is_linklike(probe_dir_raw):
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_probe_path_invalid",
            }
        probe_root = probe_root_raw.resolve()
        probe_dir = probe_dir_raw.resolve()
        if probe_root not in probe_dir.parents:
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_probe_path_invalid",
            }
        output_dir_raw = probe_dir / "o"
        if _is_linklike(output_dir_raw):
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_output_missing_or_escaped",
            }
        output_dir = output_dir_raw.resolve()
        if probe_dir not in output_dir.parents or not output_dir.is_dir():
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_output_missing_or_escaped",
            }

        artifact_refs: list[dict[str, Any]] = []
        artifacts = [item for item in item.get("artifacts") or [] if isinstance(item, dict)]
        if not artifacts:
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_has_no_artifact_evidence",
            }
        for artifact in artifacts:
            name = str(artifact.get("name") or "")
            if not name or Path(name).name != name or any(part in name for part in ("/", "\\")):
                return {
                    "schema_version": "dataflow.processing.candidate_submission.v1",
                    "valid": False,
                    "candidate_id": wanted,
                    "reason": "candidate_artifact_name_invalid",
                }
            source_raw = output_dir / name
            if _is_linklike(source_raw):
                return {
                    "schema_version": "dataflow.processing.candidate_submission.v1",
                    "valid": False,
                    "candidate_id": wanted,
                    "reason": "candidate_artifact_path_invalid",
                    "artifact_name": name,
                }
            source = source_raw.resolve()
            if output_dir not in source.parents or not source.is_file():
                return {
                    "schema_version": "dataflow.processing.candidate_submission.v1",
                    "valid": False,
                    "candidate_id": wanted,
                    "reason": "candidate_artifact_path_invalid",
                    "artifact_name": name,
                }
            expected = str(artifact.get("artifact_sha256") or "")
            if not expected:
                return {
                    "schema_version": "dataflow.processing.candidate_submission.v1",
                    "valid": False,
                    "candidate_id": wanted,
                    "reason": "candidate_artifact_identity_missing",
                    "artifact_name": name,
                }
            try:
                with source.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError:
                return {
                    "schema_version": "dataflow.processing.candidate_submission.v1",
                    "valid": False,
                    "candidate_id": wanted,
                    "reason": "candidate_artifact_unreadable",
                    "artifact_name": name,
                }
            if actual != expected:
                return {
                    "schema_version": "dataflow.processing.candidate_submission.v1",
                    "valid": False,
                    "candidate_id": wanted,
                    "reason": "candidate_artifact_identity_changed",
                    "artifact_name": name,
                }
            artifact_refs.append({"name": name, "path": str(source), "sha256": actual})

        script_path_raw = probe_dir / "c.py"
        if _is_linklike(script_path_raw):
            return {
                "schema_version": "dataflow.processing.candidate_submission.v1",
                "valid": False,
                "candidate_id": wanted,
                "reason": "candidate_script_identity_changed_or_missing",
            }
        script_path = script_path_raw.resolve()
        return {
            "schema_version": "dataflow.processing.candidate_submission.v1",
            "valid": True,
            "candidate_id": wanted,
            "script_path": str(script_path),
            "script_sha256": str(item.get("script_sha256") or ""),
            "output_dir": str(output_dir),
            "artifact_refs": artifact_refs,
            "source_execution_id": wanted,
            "execution_evidence_ref": str(item.get("candidate_id") or wanted),
        }

    def candidate_failure_details(
        self,
        candidate_id: str,
        *,
        submission: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return bounded, candidate-local facts for a failed publication.

        This is a reporting helper, not another decision layer. It projects
        facts already recorded for the selected candidate and never ranks
        candidates, infers business correctness, or exposes private paths or
        stack traces.
        """

        wanted = str(candidate_id or "").strip()
        item = next(
            (
                candidate
                for candidate in self.executions
                if str(candidate.get("candidate_id") or "") == wanted
            ),
            None,
        )
        submission = submission if isinstance(submission, dict) else {}
        reason = str(submission.get("reason") or "candidate_not_publishable")
        has_alternative = any(
            str(candidate.get("candidate_id") or "") not in {"", wanted}
            for candidate in self.executions
        )
        return _candidate_failure_details(
            wanted,
            reason,
            observation=item,
            remaining_executions=self.remaining_executions,
            has_alternative_candidate=has_alternative,
        )

    def validation_for_candidate(self, candidate_id: str) -> dict[str, Any]:
        """Return public validation facts without exposing private paths."""

        wanted = str(candidate_id or "").strip()
        item = next(
            (
                candidate
                for candidate in self.executions
                if str(candidate.get("candidate_id") or "") == wanted
            ),
            None,
        )
        if item is None:
            return {
                "schema_version": "dataflow.processing.candidate_probe_validation.v5",
                "probe_used": bool(self.executions),
                "matched_candidate_id": "",
                "execution_verified": False,
                "safe_to_submit": False,
                "reason": "selected_candidate_unknown",
                "remaining_executions": self.remaining_executions,
            }
        resolved_script = self.script_for_candidate(wanted)
        validation = self.validation_for_script(resolved_script[0] if resolved_script else "")
        validation["selected_candidate_id"] = wanted
        submission = self.candidate_submission(wanted)
        validation["safe_to_submit"] = bool(submission.get("valid"))
        if not validation["safe_to_submit"]:
            validation["reason"] = str(submission.get("reason") or "candidate_not_publishable")
            validation["submission_failure"] = self.candidate_failure_details(
                wanted,
                submission=submission,
            )
        return validation

    def record_model_selection(self, candidate_id: str) -> bool:
        """Record an explicit model submission without ranking candidates."""

        resolved = self.script_for_candidate(candidate_id)
        if resolved is None:
            return False
        self.model_selected_candidate_id = resolved[1]
        return True

    def record_submission_event(
        self,
        candidate_id: str,
        *,
        source: str = "model_tool",
    ) -> dict[str, Any]:
        """Validate and durably record one explicit model submission.

        This is intentionally separate from ``record_model_selection``: the
        latter is used by the compatibility final-JSON path and must not stop a
        still-running provider stream. Tool submissions call this method only
        after ``candidate_submission`` has proved the saved candidate usable.
        """

        wanted = str(candidate_id or "").strip()
        # ``pending_submission_event`` is the persisted dict field; use the
        # public accessor so idempotent finish/recovery calls do not attempt to
        # call that dict as a function (which used to turn a valid finish into
        # an unexplained agent failure).
        existing = self.pending_submission()
        if (
            isinstance(existing, dict)
            and str(existing.get("candidate_id") or "") == wanted
            and existing.get("status") == "ready"
        ):
            return {
                "valid": True,
                "candidate_id": wanted,
                "event": dict(existing),
                "submission": dict(existing.get("submission") or {}),
                "idempotent": True,
            }
        submission = self.candidate_submission(wanted)
        if not submission.get("valid"):
            return {
                "valid": False,
                "candidate_id": wanted,
                "reason": submission.get("reason") or "candidate_not_publishable",
                "submission": submission,
            }
        self.model_selected_candidate_id = wanted
        event = {
            "schema_version": "dataflow.processing.submission-event.v1",
            "status": "ready",
            "source": str(source or "model_tool"),
            "candidate_id": wanted,
            "script_sha256": str(submission.get("script_sha256") or ""),
            "execution_evidence_ref": str(
                submission.get("execution_evidence_ref") or wanted
            ),
            "artifact_refs": [
                {
                    "name": str(item.get("name") or ""),
                    "sha256": str(item.get("sha256") or ""),
                }
                for item in (submission.get("artifact_refs") or [])
                if isinstance(item, dict) and item.get("name")
            ],
            # This field is private probe state, never placed in the model
            # receipt. It lets a restarted owner revalidate/reuse the exact
            # already-checked artifact instead of selecting another candidate.
            "submission": dict(submission),
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "publication": "validated_candidate_without_rerun",
        }
        self.submission_event = event
        self.pending_submission_event = dict(event)
        self._persist_submission_event()
        return {
            "valid": True,
            "candidate_id": wanted,
            "event": dict(event),
            "submission": submission,
        }

    def pending_submission(self) -> dict[str, Any] | None:
        event = self.pending_submission_event
        return dict(event) if isinstance(event, dict) and event.get("status") == "ready" else None

    def acknowledge_submission_event(self) -> None:
        if not self.submission_event:
            return
        self.submission_event["status"] = "consumed"
        self.pending_submission_event = {}
        self._persist_submission_event()

    def record_recovery_selection(self, candidate_id: str) -> bool:
        """Record a runtime fallback without mislabeling it as model intent."""

        resolved = self.script_for_candidate(candidate_id)
        if resolved is None:
            return False
        self.recovery_selected_candidate_id = resolved[1]
        return True

    def apply_cell_patch(
        self,
        patches: Any,
        *,
        base_candidate_id: str | None = None,
        revision_reason: str = "",
        output_name: str = "output.xlsx",
    ) -> dict[str, Any]:
        """Apply exact cell edits through stable inspection handles.

        The runtime expands the patch into a complete replayable CLI script;
        the model never has to retype a worksheet name it already inspected.
        """

        if not isinstance(patches, list) or not patches:
            return _non_consuming_rejection(
                "cell_patch_requires_nonempty_patch_list",
                remaining_executions=self.remaining_executions,
            )
        if len(patches) > 200:
            return _non_consuming_rejection(
                "cell_patch_limit_exceeded",
                patch_limit=200,
                remaining_executions=self.remaining_executions,
            )
        grounded: list[dict[str, Any]] = []
        versions: set[str] = set()
        for index, raw in enumerate(patches, start=1):
            if not isinstance(raw, dict):
                return _non_consuming_rejection(
                    "cell_patch_item_not_object",
                    patch_index=index,
                    remaining_executions=self.remaining_executions,
                )
            handle = str(raw.get("range_handle") or "").strip()
            record = next(
                (
                    item
                    for item in self.inspection_records
                    if str(item.get("range_handle") or "") == handle
                ),
                None,
            )
            if record is None:
                return _non_consuming_rejection(
                    "unknown_range_handle",
                    patch_index=index,
                    range_handle=handle,
                    remaining_executions=self.remaining_executions,
                )
            coordinate = str(raw.get("cell") or "").strip().replace("$", "").upper()
            match = _SIMPLE_CELL_REFERENCE_RE.fullmatch(coordinate)
            if match is None or match.group("quoted") or match.group("plain"):
                return _non_consuming_rejection(
                    "cell_patch_requires_bare_a1_cell",
                    patch_index=index,
                    cell=coordinate,
                    remaining_executions=self.remaining_executions,
                )
            min_col, min_row, max_col, max_row = range_boundaries(coordinate)
            if not (
                int(record.get("min_col") or 0) <= min_col <= int(record.get("max_col") or 0)
                and int(record.get("min_row") or 0) <= min_row <= int(record.get("max_row") or 0)
                and min_col == max_col
                and min_row == max_row
            ):
                return _non_consuming_rejection(
                    "cell_patch_outside_inspected_handle",
                    patch_index=index,
                    range_handle=handle,
                    cell=coordinate,
                    inspected_range=str(record.get("range") or ""),
                    remaining_executions=self.remaining_executions,
                )
            value = raw.get("value")
            if not (value is None or isinstance(value, (str, int, float, bool))):
                return _non_consuming_rejection(
                    "cell_patch_value_type_not_supported",
                    patch_index=index,
                    remaining_executions=self.remaining_executions,
                )
            version = str(record.get("workbook_version") or "input")
            versions.add(version)
            grounded.append(
                {
                    "range_handle": handle,
                    "sheet": str(record.get("sheet") or ""),
                    "cell": coordinate,
                    "value": value,
                    "reason": _bounded_text(raw.get("reason") or revision_reason, 300),
                }
            )
        if len(versions) != 1:
            return _non_consuming_rejection(
                "cell_patch_handles_must_share_one_workbook_version",
                workbook_versions=sorted(versions),
                remaining_executions=self.remaining_executions,
            )

        version = next(iter(versions))
        latest = self.executions[-1] if self.executions else None
        root_script = ""
        prior_patches: list[dict[str, Any]] = []
        if version == "input":
            if latest is not None or base_candidate_id:
                return _non_consuming_rejection(
                    "input_patch_must_start_candidate_lineage",
                    expected_base_candidate_id=str((latest or {}).get("candidate_id") or ""),
                    remaining_executions=self.remaining_executions,
                )
            workbook_names = {
                str(item.get("workbook") or "").casefold()
                for item in (
                    next(
                        record
                        for record in self.inspection_records
                        if str(record.get("range_handle") or "") == patch["range_handle"]
                    )
                    for patch in grounded
                )
            }
            if len(workbook_names) != 1:
                return _non_consuming_rejection(
                    "cell_patch_handles_must_share_one_workbook",
                    remaining_executions=self.remaining_executions,
                )
            source_record = next(
                record
                for record in self.inspection_records
                if str(record.get("range_handle") or "") == grounded[0]["range_handle"]
            )
            source_workbook = str(source_record.get("workbook") or "")
            base_artifact_name = source_workbook
            base_path = (self.workspace_root / source_workbook).resolve()
            resolved_output_name = _safe_output_workbook_name(output_name)
        else:
            if latest is None or str(latest.get("candidate_id") or "") != version:
                return _non_consuming_rejection(
                    "cell_patch_candidate_handle_must_reference_latest_candidate",
                    expected_base_candidate_id=str((latest or {}).get("candidate_id") or ""),
                    remaining_executions=self.remaining_executions,
                )
            if str(base_candidate_id or "") != version:
                return _non_consuming_rejection(
                    "cell_patch_revision_requires_matching_base_candidate_id",
                    expected_base_candidate_id=version,
                    remaining_executions=self.remaining_executions,
                )
            source_record = next(
                record
                for record in self.inspection_records
                if str(record.get("range_handle") or "") == grounded[0]["range_handle"]
            )
            base_artifact_name = str(source_record.get("workbook") or "")
            base_path, error = self.resolve_candidate_artifact(version, base_artifact_name)
            if base_path is None:
                return _non_consuming_rejection(
                    "cell_patch_candidate_artifact_unavailable",
                    detail=error,
                    remaining_executions=self.remaining_executions,
                )
            plan = latest.get("native_patch_plan") if isinstance(latest, dict) else None
            if isinstance(plan, dict):
                source_workbook = str(plan.get("source_workbook") or "")
                root_script = str(plan.get("root_script") or "")
                prior_patches = [
                    dict(item) for item in plan.get("patches") or [] if isinstance(item, dict)
                ]
                base_artifact_name = str(plan.get("base_artifact_name") or base_artifact_name)
                resolved_output_name = str(plan.get("output_name") or base_artifact_name)
            else:
                inputs = _workspace_workbooks(self.workspace_root)
                if len(inputs) != 1:
                    return _non_consuming_rejection(
                        "cell_patch_revision_requires_one_source_workbook",
                        remaining_executions=self.remaining_executions,
                    )
                source_workbook = inputs[0].name
                replay = self.script_for_candidate(version)
                if replay is None:
                    return _non_consuming_rejection(
                        "cell_patch_parent_script_unavailable",
                        remaining_executions=self.remaining_executions,
                    )
                root_script = replay[0]
                resolved_output_name = base_artifact_name

        if not base_path.is_file():
            return _non_consuming_rejection(
                "cell_patch_base_workbook_missing",
                remaining_executions=self.remaining_executions,
            )
        workbook = load_workbook(base_path, read_only=True, data_only=False, keep_links=False)
        original_path = (self.workspace_root / source_workbook).resolve()
        original = (
            load_workbook(original_path, read_only=True, data_only=False, keep_links=False)
            if original_path.is_file()
            else None
        )
        write_targets: list[dict[str, Any]] = []
        try:
            for patch in grounded:
                if patch["sheet"] not in workbook.sheetnames:
                    return _non_consuming_rejection(
                        "cell_patch_sheet_missing_from_bound_workbook",
                        sheet=patch["sheet"],
                        remaining_executions=self.remaining_executions,
                    )
                if original is not None and patch["sheet"] in original.sheetnames:
                    before = original[patch["sheet"]][patch["cell"]].value
                    change_mode = "fill_blank" if before is None else "replace"
                else:
                    change_mode = "create"
                write_targets.append(
                    {
                        "sheet": patch["sheet"],
                        "range": patch["cell"],
                        "reason": patch["reason"] or "exact cell selected from inspected range handle",
                        "status": "explicit",
                        "change_mode": change_mode,
                    }
                )
        finally:
            workbook.close()
            if original is not None:
                original.close()

        cumulative = _merge_native_cell_patches(prior_patches, grounded)
        script = _native_cell_patch_script(
            source_workbook=source_workbook,
            output_name=resolved_output_name,
            base_artifact_name=base_artifact_name,
            root_script=root_script,
            patches=cumulative,
        )
        combined_targets: dict[tuple[str, str], dict[str, Any]] = {
            (
                str(item.get("sheet") or "").casefold(),
                str(item.get("range") or "").casefold(),
            ): {
                "sheet": str(item.get("sheet") or ""),
                "range": str(item.get("range") or ""),
                "reason": str(item.get("reason") or ""),
                "status": str(item.get("status") or "candidate"),
                "change_mode": str(item.get("change_mode") or "replace"),
            }
            for item in self.declared_write_targets
            if str(item.get("sheet") or "") and str(item.get("range") or "")
        }
        for target in write_targets:
            combined_targets[
                (target["sheet"].casefold(), target["range"].casefold())
            ] = target
        self.configure_write_targets(list(combined_targets.values()))
        observation = self.execute(
            script,
            base_candidate_id=base_candidate_id,
            revision_reason=revision_reason,
        )
        if observation.get("accepted"):
            # The native patch plan derives from this inspected version, even
            # though its standalone replay script starts from the input workspace.
            observation["source_candidate_id"] = "" if version == "input" else version
            observation["native_patch_plan"] = {
                "source_workbook": source_workbook,
                "output_name": resolved_output_name,
                "base_artifact_name": base_artifact_name,
                "root_script": root_script,
                "patches": cumulative,
            }
            observation["native_patch"] = {
                "patch_count": len(cumulative),
                "range_handles": sorted(
                    {str(item.get("range_handle") or "") for item in cumulative}
                ),
                "authority": "model_selected_cells_within_exact_inspection_handles",
            }
            probe_dir = Path(str(observation.get("probe_dir") or ""))
            if probe_dir.is_dir():
                (probe_dir / "candidate.json").write_text(
                    json.dumps(observation, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8",
                )
        return observation

    def resolve_candidate_artifact(
        self,
        candidate_id: str,
        artifact_name: str = "",
    ) -> tuple[Path | None, str]:
        """Resolve one immutable candidate artifact by its session-local handle.

        Candidate inspection tools never receive the private probe directory or
        integrity digest. Those remain runtime-only audit data.
        """

        wanted = str(candidate_id or "").strip()
        candidate = next(
            (
                item
                for item in self.executions
                if str(item.get("candidate_id") or "") == wanted
            ),
            None,
        )
        if candidate is None:
            return None, "unknown_candidate_id"
        probe_root_raw = self.probe_root
        probe_dir_raw = Path(str(candidate.get("probe_dir") or ""))
        if _is_linklike(probe_root_raw) or _is_linklike(probe_dir_raw):
            return None, "candidate_probe_path_invalid"
        probe_root = probe_root_raw.resolve()
        probe_dir = probe_dir_raw.resolve()
        if probe_root not in probe_dir.parents:
            return None, "candidate_probe_path_invalid"
        output_dir_raw = probe_dir / "o"
        if _is_linklike(output_dir_raw):
            return None, "candidate_output_missing"
        output_dir = output_dir_raw.resolve()
        if probe_dir not in output_dir.parents or not output_dir.is_dir():
            return None, "candidate_output_missing"
        readable_names = [
            str(item.get("name") or "")
            for item in candidate.get("artifacts") or []
            if isinstance(item, dict) and item.get("readable") and item.get("name")
        ]
        raw_requested = artifact_name
        requested = raw_requested if isinstance(raw_requested, str) and raw_requested.strip() else ""
        if requested:
            if requested not in readable_names:
                return None, "candidate_artifact_not_found"
            selected_name = requested
        elif len(readable_names) == 1:
            selected_name = readable_names[0]
        elif not readable_names:
            return None, "candidate_has_no_readable_artifact"
        else:
            return None, "candidate_has_multiple_artifacts_name_required"
        selected_raw = output_dir / selected_name
        if _is_linklike(selected_raw):
            return None, "candidate_artifact_path_invalid"
        selected = selected_raw.resolve()
        if output_dir not in selected.parents or not selected.is_file():
            return None, "candidate_artifact_path_invalid"
        return selected, ""

    def execution_seed_for_candidate(
        self, candidate_id: str, artifact_name: str = "",
    ) -> tuple[dict[str, Any] | None, str]:
        """Bind explicit saved files, not chronology or submission permission.

        A readable artifact from a model-program failure may be repaired after
        owner cleanup; unknown effects remain blocked by the execution gate.
        The ordinary input mapping and original-input diff baseline never change.
        """
        wanted = str(candidate_id or "").strip()
        candidate = next((x for x in self.executions if x.get("candidate_id") == wanted), None)
        if candidate is None:
            return None, "unknown_candidate_id"
        if self.script_for_candidate(wanted) is None:
            return None, "candidate_script_identity_changed_or_missing"
        artifacts = candidate.get("artifacts") or []
        if artifact_name:
            artifacts = [x for x in artifacts if isinstance(x, dict) and x.get("name") == artifact_name]
        elif candidate.get("artifact_count", len(artifacts)) != len(artifacts):
            return None, "candidate_artifact_inventory_incomplete"
        if not artifacts:
            return None, "candidate_has_no_readable_artifact"
        records = []
        names = set()
        for artifact in artifacts:
            if not isinstance(artifact, dict) or not artifact.get("readable"):
                return None, "candidate_has_unreadable_artifact"
            name = artifact.get("name")
            if (not isinstance(name, str) or not name or name in {".", ".."}
                    or any(c in name for c in ("/", "\\", ":", "\x00")) or name.casefold() in names):
                return None, "candidate_artifact_name_invalid"
            names.add(name.casefold())
            source, error = self.resolve_candidate_artifact(wanted, name)
            if error or source is None:
                return None, error or "candidate_artifact_missing"
            expected = str(artifact.get("artifact_sha256") or "")
            try:
                with source.open("rb") as stream:
                    actual = hashlib.file_digest(stream, "sha256").hexdigest()
            except OSError:
                return None, "candidate_artifact_unreadable"
            if not expected or actual != expected:
                return None, "candidate_artifact_identity_changed"
            records.append({"name": name, "sha256": expected})
        return {"candidate_id": wanted, "artifacts": records}, ""

    def _stage_execution_seed(
        self, seed: dict[str, Any], probe_dir: Path, *, snapshot_dir: Path | None = None,
    ) -> None:
        """Copy registered immutable bytes into a fresh private execution unit."""
        directory = probe_dir / ".s"
        directory.mkdir(exist_ok=False)
        for artifact in seed["artifacts"]:
            if snapshot_dir is None:
                source, error = self.resolve_candidate_artifact(seed["candidate_id"], artifact["name"])
                if error or source is None:
                    raise OSError(error or "candidate snapshot missing")
            else:
                source = snapshot_dir / artifact["name"]
                if _is_linklike(snapshot_dir) or _is_linklike(source) or not source.is_file():
                    raise OSError("candidate snapshot missing or unsafe")
            target = directory / artifact["name"]
            shutil.copyfile(source, target)
            with target.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != artifact["sha256"]:
                    raise OSError("candidate snapshot identity changed during copy")

    def _refresh_active_contract_snapshot(self) -> dict[str, Any]:
        """Freeze the current advisory declaration for the next candidate."""

        self.active_contract_snapshot = {
            "schema_version": "dataflow.processing.task-contract-snapshot.v1",
            "revision": int(self.contract_revision),
            "preserve_targets": deepcopy(self.declared_preserve_ranges),
            "preserve_issues": list(self.declared_preserve_issues),
            "write_targets": deepcopy(self.declared_write_targets),
            "write_contract_complete": bool(self.declared_write_contract_complete),
            "write_issues": list(self.declared_write_contract_issues),
            "formula_error_targets": deepcopy(self.declared_formula_error_targets),
            "formula_error_issues": list(self.declared_formula_error_target_issues),
            "contract_warnings": list(self.declared_contract_warnings),
            # Profile-derived locators are evidence available at execution
            # time, not model authority. Snapshot them so later refreshes do
            # not rewrite an immutable candidate's reconciliation facts.
            "harness_write_hints": deepcopy(self.harness_write_hints),
            "hint_decisions": deepcopy(self.harness_hint_decisions),
            "hint_issues": list(self.harness_hint_decision_issues),
        }
        return deepcopy(self.active_contract_snapshot)

    def _contract_snapshot(self) -> dict[str, Any]:
        """Return an immutable-by-convention copy for one execution."""

        if not self.active_contract_snapshot:
            return self._refresh_active_contract_snapshot()
        return deepcopy(self.active_contract_snapshot)

    def configure_task_contract(
        self,
        task_contract: dict[str, Any] | None,
        *,
        legacy_write_targets: Any = _MISSING,
    ) -> None:
        """Ground a model declaration without rewriting candidate history.

        The original task is immutable and this declaration is advisory.  A
        later model correction updates only the active declaration; each
        candidate receives the active snapshot before its script starts.
        ``legacy_write_targets`` keeps the older top-level tool parameter
        compatible while recording a conflict instead of silently unioning or
        choosing two different declarations.
        """

        contract = task_contract if isinstance(task_contract, dict) else {}
        # Contract metadata is advisory. Preserve a malformed declaration as
        # a warning so the model can correct it, but never let it block a
        # valid script or trigger a repair turn by itself.
        self.declared_contract_warnings = _task_contract_shape_warnings(
            task_contract
        )
        explicit_fields = {
            key for key in (
                "preserve_targets", "write_targets", "formula_error_targets",
                "search_hint_decisions",
            ) if key in contract
        }
        if legacy_write_targets is not _MISSING:
            explicit_fields.add("write_targets")

        nested_supplied = isinstance(contract.get("write_targets"), list)
        if legacy_write_targets is not _MISSING and nested_supplied:
            nested_grounded, _, nested_issues = _ground_declared_write_targets(
                self.workspace_root, contract,
            )
            legacy_grounded, _, legacy_issues = _ground_declared_write_targets(
                self.workspace_root, {"write_targets": legacy_write_targets},
            )
            nested_keys = _contract_target_keys(nested_grounded)
            legacy_keys = _contract_target_keys(legacy_grounded)
            if nested_keys != legacy_keys:
                self.declared_contract_warnings.append(
                    "legacy_and_nested_write_targets_conflict"
                )
                # Neither conflicting declaration is authoritative. Retain
                # only identical records; do not silently prefer one spelling.
                shared_keys = nested_keys & legacy_keys
                nested_grounded = [
                    item for item in nested_grounded
                    if _contract_target_keys([item]) <= shared_keys
                ]
                nested_issues = [*nested_issues, *legacy_issues,
                                 "legacy_and_nested_write_targets_conflict"]
            self._set_declared_write_contract(
                nested_grounded,
                bool(nested_grounded) and not nested_issues,
                nested_issues,
            )
        elif legacy_write_targets is not _MISSING:
            self._configure_declared_write_contract(
                {"write_targets": legacy_write_targets}
            )
        else:
            self._configure_declared_write_contract(contract)

        if "preserve_targets" in contract:
            preserve, preserve_issues = _ground_declared_preserve_ranges_detailed(
                self.workspace_root, contract,
            )
            self.declared_preserve_ranges = preserve
            self.declared_preserve_issues = preserve_issues
        if "formula_error_targets" in contract:
            self._configure_formula_error_targets(contract)
        if "search_hint_decisions" in contract:
            self._configure_harness_hint_decisions(contract)

        self.declared_contract_warnings.extend(
            _contract_source_quote_warnings(
                contract,
                public_task=self.public_task,
            )
        )

        # An empty task_contract is an omitted declaration, not a new version;
        # explicit empty arrays still count and clear just that field.
        if explicit_fields:
            self.contract_revision += 1
        self._refresh_active_contract_snapshot()

    def _set_declared_write_contract(
        self,
        grounded: list[dict[str, Any]],
        complete: bool,
        issues: list[str],
    ) -> None:
        self.declared_write_targets = deepcopy(grounded)
        self.declared_write_contract_complete = bool(complete)
        self.declared_write_contract_issues = list(issues)

    def configure_write_targets(self, write_targets: Any) -> None:
        """Configure legacy expected effects without changing old candidates."""

        self.configure_task_contract(
            {},
            legacy_write_targets=write_targets,
        )

    def configure_search_hint_decisions(self, decisions: Any) -> None:
        """Configure optional model dispositions for advisory search regions."""

        self.configure_task_contract(
            {"search_hint_decisions": decisions}
            if isinstance(decisions, list)
            else {"search_hint_decisions": []},
        )

    def configure_formula_error_targets(self, targets: Any) -> None:
        """Configure model-owned obligations for source formula-error cells."""

        self.configure_task_contract(
            {"formula_error_targets": targets}
            if isinstance(targets, list)
            else {"formula_error_targets": []},
        )

    def _refresh_observation_verdict(
        self,
        observation: dict[str, Any],
    ) -> None:
        """Recompute every derived verdict after retroactive contract updates."""

        observation["artifact_usable"] = _artifact_usable(observation)
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
        )
        observation["allowed_revision_cells"] = (
            _allowed_revision_cells(observation)
            if observation["revision_allowed"]
            else []
        )
        observation["review_advisories"] = _review_advisories(observation)
        observation["infrastructure_issues"] = _infrastructure_issues(observation)
        observation["evidence_status"] = _candidate_evidence_status(observation)
        observation["artifact_recovery"] = _artifact_recovery_record(observation)
        probe_dir = Path(str(observation.get("probe_dir") or ""))
        if probe_dir.is_dir():
            (probe_dir / "candidate.json").write_text(
                json.dumps(observation, ensure_ascii=False, indent=2, default=str),
                encoding="utf-8",
            )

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
        if explicitly_supplied:
            self._set_declared_write_contract(
                grounded_writes,
                writes_complete,
                write_issues,
            )
        # Omission keeps the active declaration. An explicit [] clears it and
        # remains distinguishable through ``write_contract_complete=False``.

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
        task_contract: dict[str, Any] | None = None,
        base_candidate_id: str | None = None,
        revision_reason: str = "",
        timeout_seconds: int | None = None,
        source_for_validation: str | None = None,
        execution_seed: dict[str, Any] | None = None,
        scratch_snapshot: dict[str, Any] | None = None,
        confirm_preservation: bool = False,
        confirm_observed_risks: bool = False,
        confirmation_evidence: Any = None,
        terminal_intent: bool = False,
    ) -> dict[str, Any]:
        """Execute a versioned candidate and return bounded factual observations.

        Complete scripts always read the original workspace. The runtime records
        execution order; callers do not have to name the preceding attempt.
        ``task_contract`` is captured before this candidate starts and is
        advisory evidence only. ``base_candidate_id`` is retained for legacy
        callers and exact-script confirmation, not as the input source for
        complete script execution.
        Only the core owner may supply ``execution_seed``: exact copied
        artifacts for an explicitly selected continuation, never mutable state.
        """

        text = str(script or "")
        requested_timeout = self.timeout_sec if timeout_seconds is None else int(timeout_seconds)
        if requested_timeout < 1:
            return {
                "accepted": False,
                "reason": "invalid_execution_timeout",
                "timeout_seconds": requested_timeout,
                "execution_budget_consumed": False,
            }
        effective_timeout = min(max(1, int(self.timeout_sec)), requested_timeout)
        if self.task_deadline_monotonic is not None:
            remaining = self.task_deadline_monotonic - time.monotonic()
            if remaining < 1:
                return {
                    "accepted": False,
                    "reason": "task_deadline_exhausted",
                    "timeout_seconds": effective_timeout,
                    "execution_budget_consumed": False,
                }
            effective_timeout = min(effective_timeout, max(1, int(remaining)))
        if isinstance(task_contract, dict):
            self.configure_task_contract(task_contract)
        if confirm_preservation or confirm_observed_risks:
            return self._confirm_preservation(
                text,
                base_candidate_id=base_candidate_id,
                justification=revision_reason,
                confirmation_evidence=confirmation_evidence,
            )
        if self.execution_gate.get("status") == "blocked":
            # Keep the prior model-facing error intact, but do not start a new
            # process until its owner has supplied a cleanup confirmation.
            return {
                "accepted": False,
                "reason": "execution_blocked_until_cleanup_confirmed",
                "execution_budget_consumed": False,
                "physical_execution_started": False,
                "execution_gate": dict(self.execution_gate),
                "execution_event": dict(
                    self.execution_gate.get("execution_event") or {}
                ),
                "remaining_executions": self.remaining_executions,
            }
        if self.remaining_executions <= 0:
            return {
                "accepted": False,
                "reason": "candidate_probe_budget_exhausted",
                "max_executions": max(0, int(self.max_executions)),
                "remaining_executions": 0,
            }
        validation_text = str(source_for_validation) if source_for_validation is not None else text
        # Core ordinary-Python calls execute an infrastructure wrapper, but
        # duplicate detection and all source-derived diagnostics must inspect
        # the actual model program.  Otherwise every wrapper has a different
        # digest and a repeated model program is treated as new work.
        seed = None
        if execution_seed:
            if not isinstance(execution_seed, dict) or source_for_validation is None:
                return _non_consuming_rejection("invalid_execution_seed")
            requested_artifacts = execution_seed.get("artifacts") or []
            selected_names = [x.get("name") for x in requested_artifacts if isinstance(x, dict)]
            selected_name = selected_names[0] if len(selected_names) == 1 else ""
            seed, error = self.execution_seed_for_candidate(
                str(execution_seed.get("candidate_id") or ""), selected_name,
            )
            if error or seed != execution_seed or _execution_seed_from_wrapper(text) != seed:
                return _non_consuming_rejection(error or "execution_seed_identity_mismatch")
        scratch_seed = None
        scratch_source = None
        if scratch_snapshot is not None:
            try:
                if source_for_validation is None or not isinstance(scratch_snapshot, dict):
                    raise ValueError('scratch snapshot requires the core execution owner')
                scratch_source = Path(scratch_snapshot['source'])
                adapter_root = self.probe_root / 'core-adapter'
                # Inspect links BEFORE resolving; no arbitrary caller read path.
                if (any(_is_linklike(p) for p in (scratch_source, *scratch_source.parents))
                        or not scratch_source.resolve().is_relative_to(adapter_root.resolve())):
                    raise ValueError('scratch snapshot is outside the owning adapter')
                scratch_seed = scratch_snapshot['manifest']
                if (not isinstance(scratch_seed, dict)
                        or _execution_seed_from_wrapper(text, '_SCRATCH_SEED') != scratch_seed
                        or scratch_manifest(scratch_source) != scratch_seed):
                    raise ValueError('scratch snapshot identity mismatch')
            except (OSError, ValueError, KeyError, TypeError):
                return _non_consuming_rejection('scratch_snapshot_unavailable')
        elif _execution_seed_from_wrapper(text, '_SCRATCH_SEED') is not None:
            return _non_consuming_rejection('scratch_snapshot_owner_required')
        duplicate_error = self._duplicate_script_error(validation_text, execution_seed=seed, scratch_seed=scratch_seed)
        if duplicate_error is not None:
            return duplicate_error
        try:
            tree = ast.parse(validation_text, filename="<model_program>", mode="exec")
        except SyntaxError as exc:
            return {
                "accepted": False,
                "reason": "candidate_script_syntax_error",
                "error": f"{type(exc).__name__}: {exc}",
            }
        artifact_checkpoint_advisories = _artifact_checkpoint_advisories(tree)
        if seed and structure_plan_from_script(validation_text):
            # Legacy preparation explicitly transforms ORIGINAL inputs before
            # Python starts. It cannot be silently applied to saved outputs.
            return _non_consuming_rejection(
                "continuation_does_not_accept_legacy_structure_preparation",
                message="Use the saved output files directly, or start a complete program from original inputs for legacy structure preparation.",
            )
        # ``source_for_validation`` is an internal owner bridge set only by the
        # core adapter.  Do not trust a marker embedded in model-controlled
        # text as proof that the source passed the real checks.
        core_program = source_for_validation is not None
        if not core_program and not _has_artifact_writer(tree) and not uses_workbook_api(tree):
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
        if not core_program and not all(marker in text for marker in required_markers):
            return {
                "accepted": False,
                "reason": "candidate_script_protocol_missing",
                "required_markers": list(required_markers),
            }

        contract_snapshot = self._contract_snapshot()

        latest = self.executions[-1] if self.executions else None
        # A failed attempt is not a workbook against which a revision can be
        # compared. Keep chronological history separate from artifact evidence.
        comparison = next(
            (item for item in reversed(self.executions)
             if item.get("artifacts") and all(
                 artifact.get("readable") for artifact in item["artifacts"]
             )),
            None,
        )
        previous_usable = next(
            (item for item in reversed(self.executions) if _artifact_usable(item)),
            None,
        )
        allowed_revision_cells = _allowed_revision_cells(comparison)

        probe_index = len(self.executions) + 1
        script_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()
        script_identity = script_identity_sha256(text)
        source_script_identity = script_identity_sha256(validation_text)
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
            # Never delete an existing candidate directory.  A resumed run or
            # a stale worker may already have durable evidence there; deleting
            # it makes recovery and audit impossible.  Keep the logical
            # candidate ordinal while allocating a collision-safe private
            # directory for this physical execution.
            suffix = 1
            while True:
                alternate = session_root / f"p{probe_index}x{suffix}"
                if not alternate.exists():
                    probe_dir = alternate
                    break
                if alternate.is_symlink() or session_root not in alternate.resolve().parents:
                    raise RuntimeError(
                        f"refusing to use unsafe candidate probe path: {alternate}"
                    )
                suffix += 1
        output_dir = probe_dir / "o"
        probe_dir.mkdir(parents=True, exist_ok=False)
        script_path = probe_dir / "c.py"
        script_path.write_bytes(text.encode("utf-8"))
        if source_for_validation is not None:
            # Keep the actual model source beside the wrapper so traceback line
            # numbers and offline static checks refer to the same file.
            (probe_dir / "model_program.py").write_bytes(validation_text.encode("utf-8"))
        if seed:
            try:
                self._stage_execution_seed(seed, probe_dir)
            except OSError as exc:
                return _non_consuming_rejection(
                    "execution_snapshot_unavailable", error=f"{type(exc).__name__}: snapshot copy failed",
                )
        if scratch_seed is not None:
            try:
                copy_scratch_snapshot(scratch_source, probe_dir / '.w', expected=scratch_seed)
            except (OSError, ValueError):
                return _non_consuming_rejection('scratch_snapshot_unavailable')

        if terminal_intent:
            # Persist this before starting the potentially long local process.
            # If the provider stream times out while the process is running,
            # recovery can still distinguish an explicit finish from an
            # ordinary edit that merely happened to leave a file behind.
            self.record_terminal_intent(
                candidate_id,
                source="run_python.finish",
                script_sha256=script_sha256,
                script_identity_sha256=script_identity,
                probe_dir=probe_dir,
                model_program_sha256=(hashlib.sha256(validation_text.encode("utf-8")).hexdigest()
                                      if source_for_validation is not None else None),
            )

        candidate_recalculation_mode = self._candidate_recalculation_mode()
        invocation_budget = max(1, min(int(self.total_timeout_sec), effective_timeout))
        invocation_deadline = time.monotonic() + invocation_budget
        if self.task_deadline_monotonic is not None:
            invocation_deadline = min(invocation_deadline, self.task_deadline_monotonic)
        result = run_solution_script(
            script_path=script_path,
            input_dir=workspace,
            output_dir=output_dir,
            timeout_sec=effective_timeout,
            total_timeout_sec=invocation_budget,
            sandbox_enabled=True,
            workbook_recalculation_mode=candidate_recalculation_mode,
        )
        first_event = normalize_execution_event(getattr(result, "execution_event", {}))
        first_decision = dispatch_execution_event(first_event)
        retry_budget = int(invocation_deadline - time.monotonic())
        action_id = hashlib.sha256(
            f"execute_candidate\0{candidate_id}\0{script_identity}".encode("utf-8")
        ).hexdigest()
        if (first_decision == "recover_locally"
                and first_event.get("recovery_action") == "retry_admission"
                and (first_event.get("effects") or {}).get("script") == "not_started"
                and retry_budget >= 1
                and self._consume_local_recovery(action_id)):
            first_physical_index = len(self.physical_executions) + 1
            self.physical_executions.append(
                {
                    "physical_execution_index": first_physical_index,
                    "candidate_id": candidate_id,
                    "action": "execute_candidate",
                    "source": "candidate_probe",
                    "execution_identity": _execution_identity_from_event(
                        first_event,
                        candidate_id=candidate_id,
                        physical_execution_index=first_physical_index,
                    ),
                    "probe_dir": str(probe_dir),
                    "execution_event": first_event,
                    "logical_candidate_consumed": False,
                    "dispatch_decision": first_decision,
                    "recovery_action_id": action_id,
                    "recovery_attempt": 1,
                }
            )
            retry_suffix = 1
            while (session_root / f"p{probe_index}r{retry_suffix}").exists():
                retry_suffix += 1
            probe_dir = session_root / f"p{probe_index}r{retry_suffix}"
            output_dir = probe_dir / "o"
            probe_dir.mkdir(parents=True, exist_ok=False)
            script_path = probe_dir / "c.py"
            script_path.write_bytes(text.encode("utf-8"))
            if source_for_validation is not None:
                # Admission failed before user code ran. Restore the complete
                # execution unit, not a wrapper whose sibling source is lost.
                (probe_dir / "model_program.py").write_bytes(validation_text.encode("utf-8"))
            if scratch_seed is not None:
                original_scratch = Path(self.physical_executions[-1]['probe_dir']) / '.w'
                try:
                    copy_scratch_snapshot(original_scratch, probe_dir / '.w', expected=scratch_seed)
                except (OSError, ValueError):
                    return _non_consuming_rejection('scratch_snapshot_unavailable',
                        execution={'execution_event': first_event}, logical_candidate_consumed=False)
            if seed:
                # Retry admission from the already validated snapshot, not a
                # newly resolved workbook that may have changed in the meantime.
                # The first physical directory can have a collision suffix.
                original_snapshot = Path(self.physical_executions[-1]["probe_dir"]) / ".s"
                try:
                    self._stage_execution_seed(seed, probe_dir, snapshot_dir=original_snapshot)
                except OSError:
                    return _non_consuming_rejection(
                        "execution_snapshot_unavailable", error="Snapshot restore failed before model execution",
                        execution={"execution_event": first_event},
                        logical_candidate_consumed=False,
                    )
            if terminal_intent and candidate_id in self.terminal_intents:
                intent = self.terminal_intents[candidate_id]
                intent.setdefault("original_probe_dir", intent.get("probe_dir"))
                intent["probe_dir"] = str(probe_dir)
                self._persist_terminal_intents()
            result = run_solution_script(
                script_path=script_path,
                input_dir=workspace,
                output_dir=output_dir,
                timeout_sec=min(effective_timeout, retry_budget),
                total_timeout_sec=retry_budget,
                sandbox_enabled=True,
                workbook_recalculation_mode=candidate_recalculation_mode,
            )
        artifact_observations = [
            _observe_artifact(Path(path), output_dir=output_dir)
            for path in result.output_files[:8]
        ]
        executed_structure_plan = (
            structure_plan_from_script(validation_text) if result.ok else {}
        )
        for item in artifact_observations:
            item["executed_structure_plan"] = executed_structure_plan
            native_record = getattr(result, 'workbook_operations', {}).get(item.get('name'), {})
            if native_record:
                item['workbook_operations'] = native_record
                if not native_record.get('finalization'):
                    item['executed_structure_plan'] = {native_record['source']: [
                        {key: operation[key] for key in ('sheet', 'axis', 'action', 'index', 'count')}
                        for operation in native_record['operations'] if operation['operation'] == 'edit_axis']}
            if seed:
                base = next(x for x in self.executions if x.get("candidate_id") == seed["candidate_id"])
                original_artifact = next((x for x in base.get("artifacts", [])
                                          if x.get("name") == item.get("name")), None)
                if original_artifact:
                    inherited = deepcopy(original_artifact.get("executed_structure_plan") or {})
                    original_name = str((original_artifact.get("workbook_diff") or {}).get("source") or "")
                    for name, edits in (item["executed_structure_plan"] or {}).items():
                        # Native continuation may open a scratch copy of the
                        # saved output. Its relative operation coordinates now
                        # follow the already executed whole-axis operations.
                        key = original_name if name == item["name"] and original_name else name
                        inherited.setdefault(key, []).extend(deepcopy(edits))
                    item["executed_structure_plan"] = inherited
        _attach_workbook_diffs(
            artifact_observations,
            output_files=[Path(path) for path in result.output_files[:8]],
            workspace_root=workspace,
            write_scope_ranges=self._combined_write_scope_ranges(contract_snapshot),
            workbook_evidence_store=self.workbook_evidence_store,
        )
        self._attach_excel_recalculation_feedback(
            artifact_observations,
            output_files=[Path(path) for path in result.output_files[:8]],
            workspace_root=workspace,
            probe_dir=probe_dir,
            defer_if_requested=True,
        )
        observation = {
            "accepted": True,
            "candidate_id": candidate_id,
            # Preserve the persisted lineage field for old recovery readers.
            # It is runtime-owned chronology, not an editing input.
            "base_candidate_id": str((latest or {}).get("candidate_id") or ""),
            "previous_attempt_id": str((latest or {}).get("candidate_id") or ""),
            "requested_base_candidate_id": str(base_candidate_id or ""),
            "input_version": "input",
            "comparison_candidate_id": str((comparison or {}).get("candidate_id") or ""),
            "previous_usable_candidate_id": str((previous_usable or {}).get("candidate_id") or ""),
            "revision_reason": _bounded_text(revision_reason, 500),
            "contract_revision": contract_snapshot.get("revision", 0),
            "contract_snapshot": contract_snapshot,
            "probe_index": probe_index,
            "script_sha256": script_sha256,
            "script_identity_sha256": script_identity,
            "source_script_identity_sha256": source_script_identity,
            "model_program_sha256": (hashlib.sha256(validation_text.encode("utf-8")).hexdigest()
                                     if source_for_validation is not None else None),
            **({"execution_seed": seed, "execution_base_candidate_id": seed["candidate_id"]} if seed else {}),
            **({'scratch_seed': scratch_seed} if scratch_seed is not None else {}),
            "excel_recalculation_mode": self.excel_recalculation_mode,
            "candidate_recalculation": {
                "configured_mode": self.excel_recalculation_mode,
                "execution_mode": candidate_recalculation_mode,
                "status": (
                    "deferred"
                    if candidate_recalculation_mode == "off"
                    and self.excel_recalculation_mode == "auto"
                    and self.defer_candidate_recalculation
                    else "in_session"
                ),
                "reason": (
                    "artifact_saved_before_optional_excel_recalculation"
                    if candidate_recalculation_mode == "off"
                    and self.excel_recalculation_mode == "auto"
                    and self.defer_candidate_recalculation
                    else "configured_execution_policy"
                ),
            },
            "execution": {
                "ok": result.ok,
                "returncode": result.returncode,
                "stdout_tail": result.stdout[-1500:],
                "stderr_tail": result.stderr[-5000:],
                # Runtime-owned, bounded facts distinguish a model-program
                # failure from a harness timeout without adding paths,
                # hashes, or semantic guesses to the model context.
                "execution_event": dict(getattr(result, "execution_event", {})),
                # Private process-stream evidence is kept in the candidate
                # ledger for audit/recovery.  _public_candidate_receipt does
                # not project its paths into model context.
                "execution_evidence": dict(
                    getattr(result, "execution_evidence", {}) or {}
                ),
            },
            "artifacts": artifact_observations,
            "artifact_count": len(result.output_files),
            "observation_policy": (
                "facts_only: execution status, bounded artifact readability, shape, diffs, and newly introduced formula errors; pre-existing source errors are reported but never blamed on the candidate"
            ),
            "artifact_checkpoint_advisories": artifact_checkpoint_advisories,
            "probe_dir": str(probe_dir),
            "remaining_executions": self.remaining_executions - 1,
        }
        self._apply_formula_frontier_observations(observation)
        self._apply_declared_preserve_contract(
            observation,
            contract_snapshot=contract_snapshot,
        )
        self._apply_declared_write_contract(
            observation,
            contract_snapshot=contract_snapshot,
        )
        self._apply_scope_reconciliation(
            observation,
            contract_snapshot=contract_snapshot,
        )
        self._apply_formula_error_contract(
            observation,
            contract_snapshot=contract_snapshot,
        )
        observation["contract_observations"] = _contract_observations(
            observation,
            previous_snapshot=(
                (latest or {}).get("contract_snapshot")
                if isinstance(latest, dict)
                else None
            ),
        )
        if comparison is not None and allowed_revision_cells:
            revision_scope = _assess_revision_scope(
                comparison,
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
        )
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["review_advisories"] = _review_advisories(observation)
        observation["infrastructure_issues"] = _infrastructure_issues(observation)
        observation["evidence_status"] = _candidate_evidence_status(observation)
        observation["artifact_recovery"] = _artifact_recovery_record(observation)
        if observation["revision_allowed"]:
            observation["allowed_revision_cells"] = _allowed_revision_cells(observation)
        execution_event = normalize_execution_event(
            (observation.get("execution") or {}).get("execution_event")
        )
        observation["execution"]["execution_event"] = execution_event
        dispatch_decision = dispatch_execution_event(execution_event)
        observation["dispatch_decision"] = dispatch_decision
        physical_execution_index = len(self.physical_executions) + 1
        execution_identity = _execution_identity_from_event(
            execution_event,
            candidate_id=candidate_id,
            physical_execution_index=physical_execution_index,
        )
        if (
            execution_event.get("state") in {"failed", "interrupted"}
            and execution_event.get("safe_to_retry") is not True
        ):
            # Feedback remains available when the model error is actionable,
            # but no revision may launch another physical process until the
            # lifecycle owner confirms cleanup.
            self._block_physical_execution(
                execution_event,
                candidate_id=candidate_id,
                dispatch_decision=dispatch_decision,
                execution_identity=execution_identity,
            )
            owner_cleanup = execution_event.get("owner_cleanup")
            if not isinstance(owner_cleanup, dict):
                owner_cleanup = (
                    (observation.get("execution") or {})
                    .get("execution_evidence") or {}
                ).get("owner_cleanup")
            if isinstance(owner_cleanup, dict):
                # The service supplies lifecycle facts; the probe supplies the
                # private invocation identity that binds those facts to this
                # gate.  Missing/mismatched identity remains conservative.
                self.confirm_execution_cleanup(
                    owner_cleanup,
                    execution_identity=execution_identity,
                )
        if dispatch_decision not in {"complete", "feedback_to_model"}:
            self.pending_control_event = {
                "decision": dispatch_decision,
                "execution_event": execution_event,
                "physical_execution_index": physical_execution_index,
            }
        logical_candidate_consumed = dispatch_decision in {"complete", "feedback_to_model"}
        observation["logical_candidate_consumed"] = logical_candidate_consumed
        observation["physical_execution_index"] = physical_execution_index
        self.physical_executions.append(
            {
                "physical_execution_index": observation["physical_execution_index"],
                "candidate_id": candidate_id,
                "action": "execute_candidate",
                "source": "candidate_probe",
                "execution_identity": dict(execution_identity),
                "probe_dir": str(probe_dir),
                "execution_event": dict(
                    (observation.get("execution") or {}).get("execution_event") or {}
                ),
                "logical_candidate_consumed": logical_candidate_consumed,
                "dispatch_decision": dispatch_decision,
            }
        )
        if dispatch_decision not in {"complete", "feedback_to_model"}:
            observation["accepted"] = False
            observation["reason"] = "candidate_execution_controlled_stop"
            observation["recovery_status"] = (
                "awaiting_recovery"
                if dispatch_decision in {"recover_locally", "pause_external"}
                else "awaiting_diagnosis"
            )
            observation["remaining_executions"] = self.remaining_executions
            observation["revision_allowed"] = False
        else:
            observation["check_transition"] = _candidate_check_transition(latest, observation)
            self.executions.append(observation)
            if terminal_intent and observation.get("execution_verified") and observation.get(
                "artifact_usable"
            ):
                # The event is durable before the tool result can be returned
                # to the provider.  The response drain consumes this event and
                # stops the turn without waiting for a second JSON message.
                self.record_submission_event(
                    candidate_id,
                    source="run_python.finish",
                )
        (probe_dir / "candidate.json").write_text(
            json.dumps(observation, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return observation

    def _candidate_recalculation_mode(self) -> str:
        """Return the workbook-service mode used for one candidate probe.

        Automatic calculation is the default evidence path.  The explicit
        defer flag is retained only for compatibility with callers that opt
        into an unknown-calculation state; the orchestrator leaves it false.
        Required mode remains strict.
        """

        if self.defer_candidate_recalculation and self.excel_recalculation_mode == "auto":
            return "off"
        return self.excel_recalculation_mode

    def _attach_excel_recalculation_feedback(
        self,
        observations: list[dict[str, Any]],
        *,
        output_files: list[Path],
        workspace_root: Path,
        probe_dir: Path,
        defer_if_requested: bool = False,
    ) -> None:
        """Attach bounded Excel-cache facts without mutating candidate artifacts."""

        workbook_items = [
            (index, observation, output_file)
            for index, (observation, output_file) in enumerate(
                zip(observations, output_files),
                start=1,
            )
            if observation.get("kind") == "workbook"
            and observation.get("readable")
            and output_file.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
        ]
        if not workbook_items:
            return
        if self.excel_recalculation_mode == "off":
            for _, observation, _ in workbook_items:
                observation["excel_recalculation"] = {
                    "status": "disabled",
                    "engine": "microsoft_excel",
                }
            return
        retained_items = []
        for item in workbook_items:
            _, artifact, _ = item
            if artifact.get("new_chart_axis_reference_issues"):
                artifact["excel_recalculation"] = {
                    "status": "validation_failed", "engine": "none",
                    "reason": "new_chart_axis_reference_missing", "model_actionable": True,
                }
            else:
                retained_items.append(item)
        workbook_items = retained_items
        if not workbook_items:
            return
        if self.excel_recalculation_mode == "auto":
            retained = []
            for item in workbook_items:
                _, observation, output_file = item
                if _plain_workbook_has_no_formulas(output_file):
                    observation["excel_recalculation"] = {
                        "status": "not_needed", "engine": "none",
                        "reason": "complete_package_scan_no_formula_or_calculation_object",
                        "formula_cell_count": 0, "scan_truncated": False,
                        "authority": "static_package_scan_not_excel_execution",
                    }
                else:
                    retained.append(item)
            workbook_items = retained
            if not workbook_items:
                return

        # A native workbook service may already have calculated and inspected
        # this exact saved candidate before publishing it. Consume that
        # host-owned receipt instead of opening a second Excel process. Failed
        # or incomplete receipts continue through the existing recovery path.
        pending_items = []
        saved_host_candidates: dict[int, str] = {}
        for item in workbook_items:
            _, observation, output_file = item
            same_session = (observation.get("workbook_operations") or {}).get(
                "excel_recalculation"
            )
            status = str((same_session or {}).get("status") or "")
            expected_sha = str(
                (observation.get("workbook_operations") or {}).get("sha256") or ""
            )
            actual_sha = str(observation.get("artifact_sha256") or "")
            # A missing digest is an incomplete host receipt, not a wildcard.
            # Only a receipt bound to the exact bytes observed by the host may
            # replace the independent recovery path.
            identity_matches = bool(expected_sha and actual_sha and expected_sha == actual_sha)
            receipt_complete, receipt_reason = _host_recalculation_receipt_complete(same_session)
            if (identity_matches and isinstance(same_session, dict)
                    and same_session.get("schema_version") == "dataflow.processing.excel_recalculation_receipt.v2"
                    and same_session.get("candidate_saved") is True
                    and calculation_pass_complete(same_session.get("candidate_calculation"))):
                with output_file.open("rb") as stream:
                    if hashlib.file_digest(stream, "sha256").hexdigest() == expected_sha:
                        saved_host_candidates[item[0]] = str((same_session.get("candidate_calculation") or {}).get("calculation_method") or "host")
            if status == "available" and identity_matches and receipt_complete:
                source_name = str(
                    (observation.get("workbook_operations") or {}).get("source")
                    or ""
                )
                _apply_excel_recalculation_report(
                    observation,
                    same_session,
                    source_name=source_name,
                    authority="calculated_values_from_same_private_excel_session_after_save",
                )
                continue
            if status == "not_needed" and identity_matches and receipt_complete:
                observation["excel_recalculation"] = dict(same_session)
                continue
            if status in {"available", "not_needed"} and identity_matches and not receipt_complete:
                observation["excel_recalculation_host_receipt"] = {
                    "status": "invalid",
                    "reason": f"host_receipt_incomplete:{receipt_reason}",
                }
            if status == "available" and not identity_matches:
                # A host receipt is useful only for the exact bytes it
                # inspected.  Never project it onto a later file and never
                # silently accept a stale candidate; the normal independent
                # recovery path below will either recalculate the current
                # bytes or report that evidence is unavailable.
                observation["excel_recalculation_host_receipt"] = {
                    "status": "invalid",
                    "reason": "host_receipt_artifact_identity_mismatch",
                    "expected_sha256": expected_sha,
                    "actual_sha256": actual_sha,
                }
            pending_items.append(item)
        workbook_items = pending_items
        if not workbook_items:
            return

        # An explicit compatibility caller may still request deferred auto
        # calculation, but only after complete same-session receipts have been
        # consumed above.  A real receipt must never be overwritten by a
        # synthetic ``deferred`` status.
        if (
            defer_if_requested
            and self.defer_candidate_recalculation
            and self.excel_recalculation_mode == "auto"
        ):
            for _, observation, _ in workbook_items:
                observation["excel_recalculation"] = {
                    "status": "deferred",
                    "engine": "microsoft_excel",
                    "reason": "candidate_artifact_saved_before_optional_excel_recalculation",
                    "requested_mode": "auto",
                    "calculated_values": [],
                    "calculation_deferred": True,
                    "authority": "saved_candidate_without_excel_execution",
                }
            return

        executable = find_microsoft_excel(self.excel_executable)
        if executable is None:
            for _, observation, _ in workbook_items:
                observation["excel_recalculation"] = {
                    "status": "unavailable",
                    "engine": "microsoft_excel",
                    "reason": "microsoft_excel_not_available",
                }
            return

        source_workbooks = _workspace_workbooks(workspace_root)
        recalculation_root = probe_dir / "r"
        recalculation_root.mkdir(parents=True, exist_ok=True)
        # This manifest is private, and is never included in model messages.
        cache_file = self.probe_root / "calculated-artifacts.json"
        if not self._calculated_copies and cache_file.is_file():
            try:
                self._calculated_copies = json.loads(cache_file.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self._calculated_copies = {}
        engine_stat = executable.stat()
        engine = f"{executable.resolve()}:{engine_stat.st_size}:{engine_stat.st_mtime_ns}:automatic:r1"

        def digest(path):
            with Path(path).open("rb") as stream:
                return hashlib.file_digest(stream, "sha256").hexdigest()

        queued: list[Path] = []
        copies: dict[str, Path] = {}
        copy_keys: dict[str, str] = {}
        raw_files: dict[str, Path] = {}
        ready: set[str] = set()
        candidate_keys: dict[int, str] = {}
        source_keys: dict[int, str] = {}
        source_paths: dict[int, Path] = {}
        for index, observation, output_file in workbook_items:
            source = _select_source_workbook(source_workbooks, output_file,
                (observation.get("workbook_operations") or {}).get("source"))
            if source is not None:
                source_paths[index] = source
            for label, raw in (("candidate", output_file), ("source", source)):
                if raw is None:
                    continue
                host_method = saved_host_candidates.get(index) if label == "candidate" else None
                key = hashlib.sha256((digest(raw) + engine + (host_method or "")).encode()).hexdigest()
                (candidate_keys if label == "candidate" else source_keys)[index] = key
                if key in copies:
                    continue
                raw_files[key] = raw
                cached = self._calculated_copies.get(key) or {}
                try:
                    cached_path = Path(cached["path"]).resolve()
                    if (cached_path.is_relative_to(self.probe_root.resolve()) and
                            digest(cached_path) == cached["sha256"]):
                        copies[key] = cached_path
                        ready.add(key)
                        continue
                except (OSError, KeyError, ValueError):
                    pass
                self._calculated_copies.pop(key, None)
                copy_path = recalculation_root / f"w{len(copies)}{raw.suffix.casefold()}"
                shutil.copy2(raw, copy_path)
                copies[key] = copy_path
                if host_method:
                    ready.add(key)
                    self._calculated_copies[key] = {"path": str(copy_path), "sha256": digest(copy_path)}
                    continue
                copy_keys[copy_path.name.casefold()] = key
                queued.append(copy_path)

        batch = recalculate_workbook_copies(queued, excel_executable=executable,
            timeout_sec=min(_RECALCULATION_DEADLINE_CAP_SEC, max(30, int(self.timeout_sec)))) if queued else {
                "status": "available", "items": [], "startup_method": "reuse"}
        # Use per-file completion, not the all-or-nothing batch result. A saved
        # file is reusable only after ownership cleanup is confirmed.
        cleanup_ok = batch.get("cleanup", {}).get("confirmed", True)
        item_status = {str(item.get("file", "")).casefold(): item
                       for item in batch.get("items", []) if isinstance(item, dict)}
        for path in queued:
            item = item_status.get(path.name.casefold(), {})
            if cleanup_ok and (item.get("ok") or (not item_status and batch.get("status") == "available")):
                key = copy_keys[path.name.casefold()]
                ready.add(key)
                self._calculated_copies[key] = {"path": str(path), "sha256": digest(path)}
        temporary_cache = cache_file.with_suffix(".tmp")
        temporary_cache.write_text(json.dumps(self._calculated_copies, indent=2), encoding="utf-8")
        temporary_cache.replace(cache_file)
        for key in ready:
            self.workbook_evidence_store.register_calculated_copy(raw_files[key], copies[key])

        for index, observation, output_file in workbook_items:
            candidate_key = candidate_keys[index]
            source_key = source_keys.get(index, "")
            source = source_paths.get(index)
            if candidate_key not in ready:
                item = item_status.get(copies[candidate_key].name.casefold(), {})
                observation["excel_recalculation"] = {
                    "status": "failed", "engine": "microsoft_excel",
                    "reason": item.get("error") or batch.get("reason") or "candidate_recalculation_failed",
                    "stage": item.get("stage") or batch.get("last_stage"),
                    "calculated_values": [],
                }
                continue
            focus_cells = [str(item.get("cell")) for item in
                           (observation.get("workbook_diff") or {}).get("changed_cells", [])
                           if isinstance(item, dict) and item.get("cell")]
            try:
                candidate_report = inspect_recalculated_formula_values(
                    output_file, copies[candidate_key], focus_cells=focus_cells)
            except Exception as exc:
                observation["excel_recalculation"] = {
                    "status": "failed", "candidate_calculation": "saved",
                    "engine": "microsoft_excel",
                    "reason": f"candidate_recalculation_scan_failed:{type(exc).__name__}:{_bounded_text(exc, 240)}",
                }
                continue
            source_report = {}
            if source is not None and source_key in ready:
                # Scan failures are retried from the successful calculated copy,
                # without launching Excel or spending another answer revision.
                source_report = self._source_recalculation_cache.get(source_key, {})
                if not source_report:
                    try:
                        source_report = inspect_recalculated_formula_values(source, copies[source_key])
                        if not source_report.get("scan_truncated"):
                            self._source_recalculation_cache[source_key] = {"status": "available", **source_report}
                    except Exception as exc:
                        source_report = {"status": "failed", "reason": f"source_scan_failed:{type(exc).__name__}:{_bounded_text(exc, 240)}"}
            comparison_available = bool(source is not None and source_key in ready and
                source_report and source_report.get("status") != "failed" and
                not source_report.get("scan_truncated") and
                not source_report.get("error_cells_truncated") and
                not candidate_report.get("scan_truncated") and
                not candidate_report.get("error_cells_truncated"))
            if not comparison_available:
                observation["excel_recalculation"] = {
                    "status": "incomplete", "engine": "microsoft_excel",
                    "candidate_calculation": "saved",
                    "baseline_calculation": "saved" if source_key in ready else "unavailable",
                    "error_comparison_available": False,
                    "reason": source_report.get("reason") or "baseline_or_scan_incomplete",
                    "scan_truncated": bool(candidate_report.get("scan_truncated")),
                    "calculated_values": list(candidate_report.get("calculated_values") or [])[:40],
                    "authority": "calculated_values_without_complete_error_comparison",
                }
                continue
            source_errors = {
                str(cell) for cell in source_report.get("formula_error_cells") or []
            }
            edits = (observation.get("executed_structure_plan") or {}).get(source.name, [])
            source_errors = {mapped for cell in source_errors
                             if (mapped := relocate_cell_id(cell, edits)) is not None}
            candidate_errors = {
                str(cell) for cell in candidate_report.get("formula_error_cells") or []
            }
            preexisting = sorted(candidate_errors & source_errors, key=str.casefold)
            introduced = sorted(candidate_errors - source_errors, key=str.casefold)
            observation["excel_recalculation"] = {
                "status": "available",
                "engine": "microsoft_excel",
                "startup_method": str(batch.get("startup_method") or ""),
                "candidate_calculation": "saved",
                "baseline_calculation": "saved",
                "error_comparison_available": True,
                "formula_cell_count": candidate_report.get("formula_cell_count"),
                "scan_truncated": bool(candidate_report.get("scan_truncated")),
                "new_formula_error_cells": introduced[:80],
                "preexisting_formula_error_cells": preexisting[:80],
                "calculated_values": list(candidate_report.get("calculated_values") or [])[:40],
                "authority": "calculated_values_from_disposable_candidate_copy",
            }
            observation["formula_error_cells"] = sorted(
                {
                    *[str(cell) for cell in observation.get("formula_error_cells") or []],
                    *candidate_errors,
                },
                key=str.casefold,
            )[:200]
            observation["new_formula_error_cells"] = sorted(
                {
                    *[str(cell) for cell in observation.get("new_formula_error_cells") or []],
                    *introduced,
                },
                key=str.casefold,
            )[:200]
            observation["preexisting_formula_error_cells"] = sorted(
                {
                    *[str(cell) for cell in observation.get("preexisting_formula_error_cells") or []],
                    *preexisting,
                },
                key=str.casefold,
            )[:200]
            comparison = dict(observation.get("formula_error_comparison") or {})
            comparison.update(
                {
                    "applicable": True,
                    "engine": "microsoft_excel",
                    "source": source.name,
                    "observed_error_count": len(candidate_errors),
                    "preexisting_error_count": len(preexisting),
                    "new_error_count": len(introduced),
                }
            )
            observation["formula_error_comparison"] = comparison

    def refresh_required_excel_recalculation(self, candidate_id: str) -> dict[str, Any]:
        """Compatibility entry point for existing required-mode callers."""
        return self.refresh_excel_recalculation(candidate_id)

    def refresh_excel_recalculation(self, candidate_id: str) -> dict[str, Any]:
        with self._recalculation_recovery_lock:
            return self._refresh_excel_recalculation(candidate_id)

    def _refresh_excel_recalculation(self, candidate_id: str) -> dict[str, Any]:
        """Retry auto/required Excel evidence for an existing immutable artifact.

        This operation never reruns the model script, creates a candidate, or
        consumes the candidate budget.  It exists solely to resume an
        infrastructure-interrupted verification step.
        """

        wanted = str(candidate_id or "").strip()
        observation = next(
            (
                item
                for item in self.executions
                if str(item.get("candidate_id") or "") == wanted
            ),
            None,
        )
        if observation is None:
            return _non_consuming_rejection(
                "unknown_candidate_id",
                candidate_id=wanted,
                remaining_executions=self.remaining_executions,
            )
        if self.excel_recalculation_mode not in {"auto", "required"}:
            return _non_consuming_rejection(
                "excel_recalculation_disabled",
                candidate_id=wanted,
                remaining_executions=self.remaining_executions,
            )
        workbooks = [a for a in observation.get("artifacts") or [] if a.get("kind") == "workbook"]
        if self.script_for_candidate(wanted) is None:
            return _non_consuming_rejection("candidate_script_identity_changed", candidate_id=wanted,
                                            remaining_executions=self.remaining_executions)
        for artifact in workbooks:
            artifact_path, _error = self.resolve_candidate_artifact(wanted, str(artifact.get("name") or ""))
            if artifact_path is None or not artifact.get("artifact_sha256"):
                return _non_consuming_rejection("candidate_artifact_identity_unavailable", candidate_id=wanted,
                                                remaining_executions=self.remaining_executions)
            with artifact_path.open("rb") as stream:
                signature = hashlib.file_digest(stream, "sha256").hexdigest()
            if signature != artifact["artifact_sha256"]:
                return _non_consuming_rejection("candidate_artifact_identity_changed", candidate_id=wanted,
                                                remaining_executions=self.remaining_executions)
        if workbooks and all((a.get("excel_recalculation") or {}).get("status") in {"available", "not_needed"} for a in workbooks):
            return observation
        if int(observation.get("recalculation_retry_count") or 0) >= 2:
            return _non_consuming_rejection("excel_recalculation_retry_limit", candidate_id=wanted,
                                            remaining_executions=self.remaining_executions)
        probe_root = self.probe_root.resolve()
        probe_dir = Path(str(observation.get("probe_dir") or "")).resolve()
        if probe_root not in probe_dir.parents:
            return _non_consuming_rejection(
                "candidate_probe_path_invalid",
                candidate_id=wanted,
                remaining_executions=self.remaining_executions,
            )
        output_dir = (probe_dir / "o").resolve()
        output_files: list[Path] = []
        artifact_observations: list[dict[str, Any]] = []
        for artifact in observation.get("artifacts") or []:
            if not isinstance(artifact, dict):
                continue
            output_file = (output_dir / Path(str(artifact.get("name") or "")).name).resolve()
            if output_dir not in output_file.parents or not output_file.is_file():
                continue
            output_files.append(output_file)
            artifact_observations.append(artifact)
        if not output_files:
            return _non_consuming_rejection(
                "candidate_has_no_recalculable_artifact",
                candidate_id=wanted,
                remaining_executions=self.remaining_executions,
            )
        self._source_recalculation_cache = {
            key: value
            for key, value in self._source_recalculation_cache.items()
            if value.get("status") == "available"
        }
        retry_index = int(observation.get("recalculation_retry_count") or 0) + 1
        retry_root = probe_dir / f"x{retry_index}"
        self._attach_excel_recalculation_feedback(
            artifact_observations,
            output_files=output_files,
            workspace_root=self.workspace_root.resolve(),
            probe_dir=retry_root,
        )
        observation["recalculation_retry_count"] = retry_index
        self._apply_formula_error_contract(observation)
        observation["artifact_usable"] = _artifact_usable(observation)
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["review_advisories"] = _review_advisories(observation)
        observation["infrastructure_issues"] = _infrastructure_issues(observation)
        observation["evidence_status"] = _candidate_evidence_status(observation)
        observation["artifact_recovery"] = _artifact_recovery_record(observation)
        previous = None
        for item in self.executions:
            if item is observation:
                break
            previous = item
        observation["check_transition"] = _candidate_check_transition(previous, observation)
        observation["remaining_executions"] = self.remaining_executions
        (probe_dir / "candidate.json").write_text(
            json.dumps(observation, ensure_ascii=False, indent=2, default=str),
            encoding="utf-8",
        )
        return observation

    def validation_for_script(self, script: str) -> dict[str, Any]:
        """Report whether the exact final script was successfully probed."""

        script_sha256 = hashlib.sha256(str(script or "").encode("utf-8")).hexdigest()
        script_identity = script_identity_sha256(script)
        matching = next(
            (
                item
                for item in reversed(self.executions)
                if item.get("script_identity_sha256") == script_identity
            ),
            None,
        )
        infrastructure_unknown = bool(
            matching and _required_excel_recalculation_unknown(matching)
        )
        blockers = list(_factual_blockers(matching or {}))
        advisories = list(_review_advisories(matching))
        return {
            "schema_version": "dataflow.processing.candidate_probe_validation.v4",
            "script_sha256": script_sha256,
            "script_identity_sha256": script_identity,
            "probe_used": bool(self.executions),
            "matched_candidate_id": str((matching or {}).get("candidate_id") or ""),
            "artifact_usable": bool(matching and _artifact_usable(matching)),
            "execution_verified": bool(matching and _execution_verified(matching)),
            "safe_to_submit": bool(matching and _execution_verified(matching)),
            "infrastructure_unknown": infrastructure_unknown,
            "infrastructure_issues": _infrastructure_issues(matching),
            "factual_blockers": blockers,
            "review_advisories": advisories,
            "reason": (
                "exact_final_script_executed_with_readable_artifact"
                if matching and _execution_verified(matching)
                else "required_excel_recalculation_infrastructure_unknown"
                if infrastructure_unknown
                else "exact_final_script_has_objective_failure"
                if matching and blockers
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
            "schema_version": "dataflow.processing.candidate_probe_session.v8",
            "max_executions": max(0, int(self.max_executions)),
            "execution_count": len(self.executions),
            "physical_execution_count": len(self.physical_executions),
            "physical_executions": [
                {
                    "physical_execution_index": item.get("physical_execution_index"),
                    "candidate_id": item.get("candidate_id"),
                    "action": item.get("action", "execute_candidate"),
                    "source": item.get("source", "candidate_probe"),
                    "execution_identity": dict(item.get("execution_identity") or {}),
                    "logical_candidate_consumed": item.get("logical_candidate_consumed"),
                    "execution_event": dict(item.get("execution_event") or {}),
                }
                for item in self.physical_executions
            ],
            "remaining_executions": self.remaining_executions,
            "execution_gate": dict(self.execution_gate),
            "candidate_recalculation_policy": {
                "configured_mode": self.excel_recalculation_mode,
                "execution_mode": self._candidate_recalculation_mode(),
                "initial_evidence": (
                    "deferred"
                    if self.defer_candidate_recalculation
                    and self.excel_recalculation_mode == "auto"
                    else "in_session"
                ),
                "explicit_recovery_tool": "recalculate_candidate",
            },
            "selection_policy": (
                "model_submission_first: an explicit selected_candidate_id is authoritative after "
                "deterministic validation; objective candidate ranking is recovery-only when the "
                "model does not complete"
            ),
            "selected_candidate_id": (
                self.model_selected_candidate_id
                or self.recovery_selected_candidate_id
            ),
            "selection_source": (
                "model_submission"
                if self.model_selected_candidate_id
                else "runtime_recovery"
                if self.recovery_selected_candidate_id
                else "none"
            ),
            "model_selected_candidate_id": self.model_selected_candidate_id,
            "recovery_selected_candidate_id": self.recovery_selected_candidate_id,
            "available_recovery_candidate_id": (
                (self.best_available_candidate() or ("", "", ""))[0]
            ),
            # Private audit facts only: no paths, hashes, or submission
            # payloads are exposed to the model.  This lets the outer runner
            # distinguish a model-issued finish from generic artifact
            # recovery after a provider interruption.
            "submission_event": (
                {
                    "status": str(self.submission_event.get("status") or ""),
                    "source": str(self.submission_event.get("source") or ""),
                    "candidate_id": str(self.submission_event.get("candidate_id") or ""),
                }
                if self.submission_event
                else {}
            ),
            "terminal_intents": [
                {
                    "candidate_id": str(candidate_id),
                    "status": str(item.get("status") or ""),
                    "source": str(item.get("source") or ""),
                }
                for candidate_id, item in self.terminal_intents.items()
                if isinstance(item, dict)
            ],
            "inspection_records": [
                _public_range_record(item) for item in self.inspection_records
            ],
            "candidates": [
                {
                    "candidate_id": item.get("candidate_id"),
                    "base_candidate_id": item.get("base_candidate_id"),
                    "revision_reason": item.get("revision_reason"),
                    "script_sha256": item.get("script_sha256"),
                    "script_identity_sha256": item.get("script_identity_sha256"),
                    "artifact_usable": item.get("artifact_usable"),
                    "execution_verified": item.get("execution_verified"),
                    "evidence_status": item.get("evidence_status"),
                    "candidate_recalculation": dict(
                        item.get("candidate_recalculation") or {}
                    ),
                    # The contract is captured before the physical execution
                    # and is an audit fact, not a retroactive interpretation
                    # of the latest model declaration.  Keep both the
                    # revision and the snapshot so a resumed run can explain
                    # exactly which scope was active for this candidate.
                    "contract_revision": item.get("contract_revision", 0),
                    "contract_snapshot": deepcopy(
                        item.get("contract_snapshot") or {}
                    ),
                    "contract_observations": deepcopy(
                        item.get("contract_observations") or {}
                    ),
                    "infrastructure_issues": list(
                        item.get("infrastructure_issues") or []
                    ),
                    "review_advisories": list(item.get("review_advisories") or []),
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
                    "workbook_evidence": _candidate_workbook_evidence_summary(item),
                    "objective_failure_facts": sorted(
                        _candidate_failure_facts(item),
                        key=str.casefold,
                    ),
                    "artifact_recovery": dict(item.get("artifact_recovery") or {}),
                    "artifact_checkpoint_advisories": list(
                        item.get("artifact_checkpoint_advisories") or []
                    ),
                    "formula_frontier_advisories": list(
                        item.get("formula_frontier_advisories") or []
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
        """Return a recovery candidate supported by objective runtime facts.

        Candidate scripts remain private probe artifacts and are deliberately
        omitted from ``report``. This method is never normal submission policy;
        it is used only after the model fails to produce a usable completion.
        A descendant replaces the incumbent only
        when it clears every objective blocker or has a strict subset of the
        incumbent's exact failure facts.  Equal or incomparable candidates
        retain the earlier artifact; no semantic score or heuristic tie-break
        participates in selection.
        """

        probe_root = self.probe_root.resolve()
        selected, selection_reason = _select_objective_incumbent(self.executions)
        if selected is None:
            return None
        ranked = [selected] + [
            item
            for item in self.executions
            if item is not selected
            and _artifact_usable(item)
            and not _required_excel_recalculation_unknown(item)
        ]
        for item in ranked:
            if self.script_for_candidate(str(item.get("candidate_id") or "")) is None:
                continue
            probe_dir = Path(str(item.get("probe_dir") or "")).resolve()
            if probe_root not in probe_dir.parents:
                continue
            script_path = (probe_dir / "c.py").resolve()
            if probe_dir not in script_path.parents or not script_path.is_file():
                continue
            try:
                raw_script = script_path.read_bytes()
                script = raw_script.decode("utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            script_sha256 = hashlib.sha256(raw_script).hexdigest()
            if script_sha256 != item.get("script_sha256"):
                continue
            reason = (
                selection_reason
                if item is selected
                else "fallback_after_selected_candidate_integrity_ticket_failed"
            )
            return str(item.get("candidate_id") or ""), script, reason
        return None

    def _duplicate_script_error(
        self, script: str, *, execution_seed: dict[str, Any] | None = None,
        scratch_seed: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if not self.executions:
            return None
        latest = self.executions[-1]
        latest_id = str(latest.get("candidate_id") or "")
        script_identity = script_identity_sha256(script)
        prior_identity = latest.get("source_script_identity_sha256") or latest.get(
            "script_identity_sha256"
        )
        if (script_identity == prior_identity and (latest.get("execution_seed") or None) == execution_seed
                and latest.get('scratch_seed') == scratch_seed):
            return _non_consuming_rejection(
                "revision_script_is_unchanged",
                candidate_id=latest_id,
                message="This script was already executed. Inspect its recorded result or submit a changed script.",
                remaining_executions=self.remaining_executions,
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
        if script_identity_sha256(script) != latest.get("script_identity_sha256"):
            return _non_consuming_rejection(
                "preservation_confirmation_script_must_be_unchanged",
                expected_base_candidate_id=latest_id,
                remaining_executions=self.remaining_executions,
            )
        risks = _preservation_risks(latest)
        scope_risks = _scope_review_risks(latest)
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
                },
                key=str.casefold,
            ),
            "authority": "same_model_explicit_confirmation",
            "observed_risk_types": [
                *(("destructive_value_transition",) if risks else ()),
                *(("model_harness_scope_divergence",) if scope_risks else ()),
            ],
        }
        latest["execution_verified"] = _execution_verified(latest)
        latest["factual_blockers"] = _factual_blockers(latest)
        latest["review_advisories"] = _review_advisories(latest)
        latest["infrastructure_issues"] = _infrastructure_issues(latest)
        latest["evidence_status"] = _candidate_evidence_status(latest)
        latest["revision_allowed"] = bool(self.remaining_executions > 0)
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
            observation["formula_frontier_advisories"] = []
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
        observation["formula_frontier_advisories"] = [
            {
                **item,
                "authority": "advisory_only",
                "message": (
                    "A blank adjacent to a repeated formula pattern may be intentional. "
                    "Inspect it only when the public task or local evidence makes it relevant; "
                    "no fill or confirmation is required."
                ),
            }
            for item in unresolved[:80]
        ]

    def _apply_declared_preserve_contract(
        self,
        observation: dict[str, Any],
        *,
        contract_snapshot: dict[str, Any] | None = None,
    ) -> None:
        snapshot = contract_snapshot or self._contract_snapshot()
        preserve_ranges = list(snapshot.get("preserve_targets") or [])
        if not preserve_ranges:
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
                    preserve_ranges,
                )
            )
        observation["declared_preserve_violations"] = violations[:200]
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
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
        *,
        contract_snapshot: dict[str, Any] | None = None,
    ) -> None:
        """Compare the model's expected edit shape with the observed diff.

        This is deliberately not a semantic judge.  The model keeps authority
        over which cells should change; the runtime checks only whether the
        executed candidate did what the model said it would do.  Older payloads
        without typed write targets retain the historical behavior.
        """

        snapshot = contract_snapshot or self._contract_snapshot()
        observation["declared_effect_observation"] = _observe_declared_effect(
            observation,
            declared_targets=list(snapshot.get("write_targets") or []),
            harness_hints=list(snapshot.get("harness_write_hints") or []),
            declaration_complete=bool(snapshot.get("write_contract_complete")),
            grounding_issues=list(snapshot.get("write_issues") or []),
        )
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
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

    def _combined_write_scope_ranges(
        self,
        contract_snapshot: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        """Return the model/harness union used only as a mutation boundary."""

        snapshot = contract_snapshot or self._contract_snapshot()
        return [
            *list(snapshot.get("write_targets") or []),
            *list(snapshot.get("harness_write_hints") or []),
        ]

    def _apply_scope_reconciliation(
        self,
        observation: dict[str, Any],
        *,
        contract_snapshot: dict[str, Any] | None = None,
    ) -> None:
        snapshot = contract_snapshot or self._contract_snapshot()
        observation["write_scope_reconciliation"] = _reconcile_write_scope(
            observation,
            declared_targets=list(snapshot.get("write_targets") or []),
            harness_hints=list(snapshot.get("harness_write_hints") or []),
            hint_decisions=list(snapshot.get("hint_decisions") or []),
            decision_issues=list(snapshot.get("hint_issues") or []),
        )
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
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
        *,
        contract_snapshot: dict[str, Any] | None = None,
    ) -> None:
        snapshot = contract_snapshot or self._contract_snapshot()
        observation["formula_error_obligations"] = _observe_formula_error_obligations(
            observation,
            workspace_root=self.workspace_root,
            declared_targets=list(snapshot.get("formula_error_targets") or []),
            grounding_issues=list(snapshot.get("formula_error_issues") or []),
        )
        observation["execution_verified"] = _execution_verified(observation)
        observation["factual_blockers"] = _factual_blockers(observation)
        observation["revision_allowed"] = bool(
            observation.get("remaining_executions", self.remaining_executions) > 0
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
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_artifact_writer_call(node):
            return True
    return False


def _is_artifact_writer_call(node: ast.Call) -> bool:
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
    if isinstance(node.func, ast.Attribute):
        return node.func.attr.casefold() in writer_methods
    if not isinstance(node.func, ast.Name) or node.func.id != "open":
        return False
    mode: str | None = None
    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
        mode = str(node.args[1].value)
    for keyword in node.keywords:
        if keyword.arg == "mode" and isinstance(keyword.value, ast.Constant):
            mode = str(keyword.value.value)
    return bool(mode and any(marker in mode for marker in ("w", "a", "x", "+")))


def _artifact_checkpoint_advisories(tree: ast.AST) -> list[dict[str, Any]]:
    """Surface risky assertion ordering without changing script semantics.

    An assertion before the first artifact write in the same lexical scope can
    discard otherwise useful work if it is a model-authored postcondition.
    Static syntax cannot prove whether an assertion is a legitimate input
    precondition, so this record is deliberately advisory and never blocks or
    rewrites the candidate.
    """

    advisories: list[dict[str, Any]] = []

    def direct_nodes(scope: ast.AST) -> list[ast.AST]:
        found: list[ast.AST] = []
        stack = list(getattr(scope, "body", []) or [])
        while stack:
            node = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            found.append(node)
            stack.extend(ast.iter_child_nodes(node))
        return found

    scopes: list[tuple[str, ast.AST]] = [("module", tree)]
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scopes.append((str(node.name), node))
    for scope_name, scope in scopes:
        nodes = direct_nodes(scope)
        writer_lines = sorted(
            int(getattr(node, "lineno", 0) or 0)
            for node in nodes
            if isinstance(node, ast.Call) and _is_artifact_writer_call(node)
        )
        assertion_lines = sorted(
            int(getattr(node, "lineno", 0) or 0)
            for node in nodes
            if isinstance(node, ast.Assert)
        )
        if not writer_lines or not assertion_lines:
            continue
        early_assertions = [line for line in assertion_lines if line < writer_lines[0]]
        if not early_assertions:
            continue
        advisories.append(
            {
                "code": "assertion_precedes_first_artifact_checkpoint",
                "scope": scope_name,
                "assertion_lines": early_assertions[:8],
                "first_artifact_writer_line": writer_lines[0],
                "authority": "advisory_only",
                "message": (
                    "Keep true input preconditions before execution. If these assertions are "
                    "postcondition or semantic self-checks, persist the candidate first so a "
                    "failed self-check cannot erase a readable artifact."
                ),
            }
        )
    return advisories[:8]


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


def _candidate_failure_details(
    candidate_id: str,
    reason: str,
    *,
    observation: dict[str, Any] | None,
    remaining_executions: int,
    has_alternative_candidate: bool,
) -> dict[str, Any]:
    """Build a bounded, candidate-local publication failure fact.

    The publication path is intentionally strict, but a strict rejection is
    only useful to the model when it names the actual stage and evidence. This
    helper projects facts already attached to the selected candidate; it never
    evaluates task semantics or chooses a replacement candidate.
    """

    item = observation if isinstance(observation, dict) else {}
    execution = item.get("execution") or {}
    artifacts = [
        artifact
        for artifact in item.get("artifacts") or []
        if isinstance(artifact, dict)
    ]
    affected_cells: list[str] = []
    issue_messages: list[str] = []
    issue_codes: list[str] = []
    for artifact in artifacts:
        for cell in _blocking_formula_error_cells(artifact):
            value = str(cell or "").strip()
            if value and value not in affected_cells:
                affected_cells.append(value)
        for issue in (artifact.get("workbook_diff") or {}).get(
            "proven_formula_issues"
        ) or []:
            if not isinstance(issue, dict):
                continue
            value = str(issue.get("cell") or "").strip()
            if value and value not in affected_cells:
                affected_cells.append(value)
            code = _bounded_text(issue.get("code"), 100)
            if code and code not in issue_codes:
                issue_codes.append(code)
            message = _bounded_text(issue.get("message"), 220)
            if message and message not in issue_messages:
                issue_messages.append(message)

    stderr = _bounded_text(execution.get("stderr_tail"), 600)
    stderr = re.sub(
        r"(?i)(?<![A-Za-z0-9_])[A-Z]:[\\/][^\r\n]*",
        "<private_path>",
        stderr,
    )
    static_cycle = any(
        code in {"new_static_formula_cycle", "static_formula_cycle"}
        for code in issue_codes
    )
    if reason == "required_excel_recalculation_unknown":
        stage = "recalculation"
        failure_type = "calculation_unknown"
        evidence_source = "excel_recalculation"
    elif static_cycle and not stderr:
        # Formula topology is a deterministic static check.  It is not an
        # Excel recalculation result and must not be routed into the same
        # objective repair loop as a runtime #REF!/calculation failure.
        stage = "publication"
        failure_type = "static_formula_cycle"
        evidence_source = "static_formula_topology"
    elif not item:
        stage = "publication"
        failure_type = reason
        evidence_source = "publication_record"
    elif not bool(execution.get("ok")):
        stage = "execution"
        failure_type = "execution_error"
        evidence_source = "candidate_execution"
    elif affected_cells or issue_messages:
        stage = "recalculation"
        failure_type = "formula_error"
        evidence_source = "saved_artifact_formula_diff"
    elif not artifacts or any(not artifact.get("readable") for artifact in artifacts):
        stage = "artifact"
        failure_type = "artifact_error"
        evidence_source = "saved_artifact_readability"
    else:
        stage = "publication"
        failure_type = reason
        evidence_source = "publication_record"

    message = stderr or (issue_messages[0] if issue_messages else reason)
    if static_cycle and not stderr and not issue_messages:
        message = (
            "new static formula cycle at "
            + ", ".join(affected_cells[:8])
        )
    elif affected_cells and not stderr and not issue_messages:
        message = (
            "deterministic formula/error evidence at "
            + ", ".join(affected_cells[:8])
        )
    allowed_actions: list[str] = []
    if has_alternative_candidate:
        allowed_actions.append("select_other_observed_candidate")
    if item and remaining_executions > 0:
        allowed_actions.append("revise_and_execute")
    allowed_actions.append("submit_new_complete_script")
    return {
        "candidate_id": str(candidate_id or ""),
        "stage": stage,
        "type": failure_type,
        "evidence_source": evidence_source,
        "issue_codes": issue_codes[:8],
        "message": _bounded_text(message, 600),
        "affected_cells": affected_cells[:12],
        "submission_status": "not_published",
        "allowed_actions": allowed_actions,
    }


def _workspace_workbooks(workspace_root: Path) -> list[Path]:
    return sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )


def _safe_output_workbook_name(value: Any) -> str:
    name = Path(str(value or "output.xlsx")).name
    if Path(name).suffix.casefold() not in {".xlsx", ".xlsm", ".xltx", ".xltm"}:
        return "output.xlsx"
    return name


def _merge_native_cell_patches(
    previous: list[dict[str, Any]],
    current: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep one last-write-wins edit per exact worksheet cell."""

    merged: dict[tuple[str, str], dict[str, Any]] = {}
    order: list[tuple[str, str]] = []
    for raw in [*previous, *current]:
        if not isinstance(raw, dict):
            continue
        sheet = str(raw.get("sheet") or "")
        cell = str(raw.get("cell") or "").replace("$", "").upper()
        key = (sheet.casefold(), cell.casefold())
        if not sheet or not _SIMPLE_CELL_REFERENCE_RE.fullmatch(cell):
            continue
        if key not in merged:
            order.append(key)
        merged[key] = {
            "range_handle": str(raw.get("range_handle") or ""),
            "sheet": sheet,
            "cell": cell,
            "value": raw.get("value"),
            "reason": _bounded_text(raw.get("reason"), 300),
        }
    return [merged[key] for key in order]


def _native_cell_patch_script(
    *,
    source_workbook: str,
    output_name: str,
    base_artifact_name: str,
    root_script: str,
    patches: list[dict[str, Any]],
) -> str:
    """Build a standalone replay script for a model-selected local patch."""

    public_patches = [
        {
            "sheet": str(item.get("sheet") or ""),
            "cell": str(item.get("cell") or ""),
            "value": item.get("value"),
        }
        for item in patches
    ]
    patch_json = json.dumps(public_patches, ensure_ascii=False, separators=(",", ":"))
    return f'''from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

from openpyxl import load_workbook

SOURCE_WORKBOOK = {json.dumps(Path(source_workbook).name, ensure_ascii=False)}
OUTPUT_NAME = {json.dumps(_safe_output_workbook_name(output_name), ensure_ascii=False)}
BASE_ARTIFACT_NAME = {json.dumps(Path(base_artifact_name).name, ensure_ascii=False)}
ROOT_SCRIPT = {json.dumps(str(root_script or ""), ensure_ascii=False)}
PATCHES = json.loads({json.dumps(patch_json, ensure_ascii=False)})


def _run_root_script(input_dir: Path, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    old_argv = list(sys.argv)
    try:
        sys.argv = ["candidate.py", "--input", str(input_dir), "--output_path_dir", str(output_dir)]
        namespace = {{"__name__": "__main__", "__file__": "<candidate.py>"}}
        try:
            exec(compile(ROOT_SCRIPT, "<candidate.py>", "exec"), namespace)
        except SystemExit as exc:
            if exc.code not in (None, 0):
                raise RuntimeError(f"base candidate exited with code {{exc.code}}") from exc
    finally:
        sys.argv = old_argv
    exact = [path for path in output_dir.rglob("*") if path.is_file() and path.name.casefold() == BASE_ARTIFACT_NAME.casefold()]
    if len(exact) != 1:
        raise RuntimeError(f"expected one base artifact named {{BASE_ARTIFACT_NAME}}, found {{len(exact)}}")
    return exact[0]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True)
    parser.add_argument("--output_path_dir", required=True)
    args = parser.parse_args()
    input_dir = Path(args.input)
    output_dir = Path(args.output_path_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    base_dir = output_dir / ".base"
    source = _run_root_script(input_dir, base_dir) if ROOT_SCRIPT else input_dir / SOURCE_WORKBOOK
    if not source.is_file():
        raise FileNotFoundError(source)
    workbook = load_workbook(source, keep_vba=source.suffix.casefold() in {{".xlsm", ".xltm"}})
    try:
        for patch in PATCHES:
            worksheet = workbook[patch["sheet"]]
            worksheet[patch["cell"]] = patch.get("value")
        workbook.save(output_dir / OUTPUT_NAME)
    finally:
        workbook.close()
        if base_dir.is_dir():
            shutil.rmtree(base_dir)


if __name__ == "__main__":
    main()
'''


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


def _candidate_failure_facts(observation: dict[str, Any]) -> frozenset[str]:
    """Return exact, objective failure facts used for candidate replacement.

    The selector intentionally ignores scores, task semantics, heuristic
    warnings, and model confidence.  Cell-level identifiers prevent a repair
    that merely moves an error elsewhere from looking like an improvement.
    """

    facts: set[str] = set()
    execution = observation.get("execution") or {}
    if not execution.get("ok"):
        facts.add("execution:failed")
    artifacts = [
        item
        for item in observation.get("artifacts") or []
        if isinstance(item, dict)
    ]
    if not artifacts:
        facts.add("artifact:missing")
    for artifact in artifacts:
        name = str(artifact.get("name") or "unknown")
        if not artifact.get("readable"):
            facts.add(f"artifact_unreadable:{name}")
        for cell in _blocking_formula_error_cells(artifact):
            facts.add(f"formula_error:{cell}")
        for issue in artifact.get("new_chart_axis_reference_issues") or []:
            facts.add(f"chart_axis_reference:{name}:{issue['part']}:{issue['axis_id']}:{issue['missing_axis_id']}")
        workbook_diff = artifact.get("workbook_diff") or {}
        for issue in workbook_diff.get("proven_formula_issues") or []:
            if not isinstance(issue, dict):
                continue
            facts.add(
                "proven_formula_issue:"
                f"{issue.get('cell') or 'unknown'}:"
                f"{issue.get('code') or 'unknown'}"
            )
    return frozenset(facts)


def _is_candidate_descendant(
    candidate: dict[str, Any],
    ancestor: dict[str, Any],
    *,
    by_id: dict[str, dict[str, Any]],
) -> bool:
    ancestor_id = str(ancestor.get("candidate_id") or "")
    current_id = str(candidate.get("base_candidate_id") or "")
    visited: set[str] = set()
    while current_id and current_id not in visited:
        if current_id == ancestor_id:
            return True
        visited.add(current_id)
        current = by_id.get(current_id)
        if current is None:
            return False
        current_id = str(current.get("base_candidate_id") or "")
    return False


def _select_objective_incumbent(
    executions: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, str]:
    """Select by monotonic objective evidence; retain ties and trade-offs."""

    usable = sorted(
        (
            item
            for item in executions
            if _artifact_usable(item)
            and not _required_excel_recalculation_unknown(item)
        ),
        key=lambda item: int(item.get("probe_index") or 0),
    )
    if not usable:
        return None, (
            "required_evidence_infrastructure_unknown"
            if any(_required_excel_recalculation_unknown(item) for item in executions)
            else "no_usable_candidate"
        )
    incumbent = usable[0]
    reason = (
        "first_fully_verified_candidate"
        if _execution_verified(incumbent)
        else "earliest_recoverable_artifact_after_unresolved_execution_failure"
    )
    by_id = {
        str(item.get("candidate_id") or ""): item
        for item in executions
        if str(item.get("candidate_id") or "")
    }
    for candidate in usable[1:]:
        if not _is_candidate_descendant(candidate, incumbent, by_id=by_id):
            continue
        if _execution_verified(incumbent):
            continue
        if _execution_verified(candidate):
            incumbent = candidate
            reason = "later_candidate_cleared_all_objective_blockers"
            continue
        candidate_facts = _candidate_failure_facts(candidate)
        incumbent_facts = _candidate_failure_facts(incumbent)
        if candidate_facts < incumbent_facts:
            incumbent = candidate
            reason = "later_candidate_strictly_reduced_objective_failure_facts"
    return incumbent, reason


def _artifact_recovery_record(observation: dict[str, Any]) -> dict[str, Any]:
    artifacts = [
        item
        for item in observation.get("artifacts") or []
        if isinstance(item, dict) and item.get("readable")
    ]
    execution = observation.get("execution") or {}
    if execution.get("ok") and artifacts:
        status = "verified_process_left_readable_artifact"
    elif artifacts:
        status = "recoverable_artifact_preserved_after_nonzero_exit"
    else:
        status = "no_readable_artifact_to_recover"
    return {
        "status": status,
        "artifact_names": [str(item.get("name") or "") for item in artifacts],
        "policy": (
            "candidate outputs live in an isolated immutable attempt directory; "
            "a later assertion failure does not delete an already written artifact"
        ),
    }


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
        and not _required_excel_recalculation_unknown(observation)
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
        and all(
            bool(item.get("readable"))
            and not _blocking_formula_error_cells(item)
            and not item.get("new_chart_axis_reference_issues")
            for item in artifacts
            if isinstance(item, dict)
        )
    )


def _factual_blockers(observation: dict[str, Any]) -> list[str]:
    blockers: list[str] = []
    execution = observation.get("execution") or {}
    if not execution.get("ok"):
        blockers.append("candidate_execution_failed")
    artifacts = observation.get("artifacts") or []
    if not artifacts:
        blockers.append("candidate_produced_no_artifact")
    for artifact in artifacts:
        if not artifact.get("readable"):
            blockers.append(f"artifact_unreadable:{artifact.get('name') or 'unknown'}")
        if _blocking_formula_error_cells(artifact):
            blockers.append(f"formula_error_cells:{artifact.get('name') or 'unknown'}")
        for issue in artifact.get("new_chart_axis_reference_issues") or []:
            blockers.append(f"new_chart_axis_reference:{artifact.get('name')}:{issue['part']}:"
                            f"axis {issue['axis_id']} crossAx={issue['missing_axis_id']} has no declared axis")
        workbook_diff = artifact.get("workbook_diff") or {}
        for issue in workbook_diff.get("proven_formula_issues") or []:
            blockers.append(
                "proven_formula_issue:"
                f"{issue.get('cell') or 'unknown'}:"
                f"{issue.get('code') or 'unknown'}"
            )
    return blockers


def _candidate_check_snapshot(observation: dict[str, Any]) -> dict[tuple[str, str], dict[str, Any]]:
    """Project existing checks, not a new validator or a business verdict.

    Missing/partial evidence cannot establish absence. Artifact names and source
    bindings must match before comparing workbooks; no guessed rename mapping.
    """
    checks: dict[tuple[str, str], dict[str, Any]] = {}

    def add(check: str, artifact: str, complete: bool, issues: list[str], source: str = "",
            coverage: str = "coverage_not_recorded") -> None:
        checks[(check, artifact)] = {
            "complete": complete, "issues": set(issues), "source": source,
            "coverage": "complete" if complete else coverage,
        }

    execution = observation.get("execution") or {}
    event = execution.get("execution_event") or {}
    finished = execution.get("returncode") is not None and event.get("state") != "interrupted"
    ok = execution.get("ok") is True
    add("execution", "", finished, [] if ok else ["candidate_execution_failed"],
        coverage=str(event.get("code") or event.get("state") or "not_run"))
    artifacts = observation.get("artifacts") or []
    add("artifact_delivery", "", ok, [] if artifacts else ["candidate_produced_no_artifact"],
        coverage="execution_not_successful")
    for artifact in artifacts:
        name = str(artifact.get("name") or "")
        readable = artifact.get("readable") is True
        add("artifact_readability", name, ok and isinstance(artifact.get("readable"), bool),
            [] if readable else ["artifact_unreadable"], coverage="execution_not_successful")
        if artifact.get("kind") != "workbook":
            continue
        diff = artifact.get("workbook_diff") or {}
        topology = diff.get("formula_topology_delta") or {}
        issues = diff.get("proven_formula_issues") or []
        # Both static checks contribute to the same existing blocker domain.
        # A limit reached or unresolved reference prevents a claim of absence.
        static_complete = bool(
            ok and readable and diff.get("applicable") is True
            and diff.get("scan_truncated") is False and len(issues) < 40
            and topology.get("applicable") is True
            and topology.get("candidate_unresolved_reference_count") == 0
            and not topology.get("new_cycle_components_truncated", True)
            and not topology.get("new_cycle_component_cells_truncated", True)
        )
        static_coverage = (
            "artifact_unreadable" if not readable else
            "truncated" if (diff.get("scan_truncated") or len(issues) >= 40
                            or topology.get("new_cycle_components_truncated")
                            or topology.get("new_cycle_component_cells_truncated")) else
            "unresolved_references" if topology.get("candidate_unresolved_reference_count") else
            str(topology.get("reason") or diff.get("reason") or "coverage_not_recorded")
        )
        add("static_formulas", name, static_complete, [
            f"{item.get('cell') or 'unknown'}:{item.get('code') or 'unknown'}"
            for item in issues if isinstance(item, dict)
        ], str(diff.get("source") or ""), static_coverage)
        recalc = artifact.get("excel_recalculation") or {}
        comparison = artifact.get("formula_error_comparison") or {}
        errors = list(recalc.get("new_formula_error_cells") or [])
        # Old disposable-copy records do not prove full baseline coverage.
        # They remain usable observations, but cannot clear an earlier issue.
        complete, incomplete_reason = _host_recalculation_receipt_complete(recalc)
        no_formulas = (recalc.get("status") == "not_needed"
                       and recalc.get("formula_cell_count") == 0
                       and recalc.get("scan_truncated") is False)
        add("calculated_formula_errors", name,
            bool(ok and readable and (complete or no_formulas)
                 and len(errors) < 80 and not recalc.get("formula_error_cells_truncated")),
            [str(cell) for cell in errors],
            str(recalc.get("source") or comparison.get("source") or diff.get("source") or ""),
            "truncated" if (recalc.get("scan_truncated") or len(errors) >= 80
                            or recalc.get("formula_error_cells_truncated")) else
            str(recalc.get("reason") or (recalc.get("status") if recalc.get("status") != "available"
                                        else incomplete_reason) or "not_run"))
    return checks


def _candidate_check_transition(previous: dict[str, Any] | None,
                                current: dict[str, Any]) -> dict[str, Any] | None:
    """Describe check changes without changing eligibility or taking an action.

    'no_longer_detected' means absence in a completed equivalent check, not
    semantic correctness. Dropped artifacts/checks are unknown, never resolved.
    """
    if not previous:
        return None
    before, after = _candidate_check_snapshot(previous), _candidate_check_snapshot(current)
    changes = []
    for key in sorted(before.keys() | after.keys()):
        missing = {"complete": False, "issues": set(), "source": "", "coverage": "check_not_present"}
        old = before.get(key, missing)
        new = after.get(key, missing)
        if not old["issues"] and not new["issues"]:
            continue
        same_source = old["source"] == new["source"]
        old_complete, new_complete = old["complete"] and same_source, new["complete"] and same_source
        row: dict[str, Any] = {"check": key[0]}
        if key[1]:
            row["artifact"] = key[1]
        groups = {
            "still_present": old["issues"] & new["issues"] if same_source else set(),
            "newly_detected" if old_complete else "observed_now":
                new["issues"] - (old["issues"] if same_source else set()),
            "no_longer_detected" if new_complete else "absence_not_confirmed":
                old["issues"] - (new["issues"] if same_source else set()),
        }
        for state, values in groups.items():
            if values:
                row[state] = sorted(values)[:4]
                if len(values) > 4:
                    row[f"{state}_count"] = len(values)
                    row["samples_truncated"] = True
        if "absence_not_confirmed" in row:
            row["current_check"] = (
                "check_not_present" if key not in after else
                new["coverage"] if same_source else "source_binding_changed"
            )
        changes.append(row)
    if not changes:
        return None
    return {
        "compared_with": str(previous.get("candidate_id") or ""),
        "checks": changes[:8],
        "checks_truncated": len(changes) > 8,
        "meaning": "check changes, not answer correctness; partial checks retain their known facts",
    }


def _required_excel_recalculation_unknown(observation: dict[str, Any] | None) -> bool:
    """Return True only when required workbook evidence is unavailable.

    Missing infrastructure is neither a pass nor a business failure.  It is a
    resumable third state and must not trigger another model generation.
    """

    if not isinstance(observation, dict):
        return False
    if str(observation.get("excel_recalculation_mode") or "off") != "required":
        return False
    execution = observation.get("execution") or {}
    if not execution.get("ok"):
        return False
    workbooks = [
        item
        for item in observation.get("artifacts") or []
        if isinstance(item, dict)
        and item.get("kind") == "workbook"
        and item.get("readable")
    ]
    return bool(
        workbooks
        and any(
            str((item.get("excel_recalculation") or {}).get("status") or "")
            != "available"
            for item in workbooks
        )
    )


def _infrastructure_issues(observation: dict[str, Any] | None) -> list[str]:
    issues: list[str] = []
    execution = (observation or {}).get("execution") or {}
    event = execution.get("execution_event") if isinstance(execution, dict) else {}
    if (
        isinstance(event, dict)
        and event.get("state") in {"failed", "interrupted"}
        and event.get("origin") in {"harness", "provider", "unknown"}
        and event.get("model_actionable") is False
    ):
        issues.append(
            "execution_infrastructure_interruption:"
            f"{event.get('stage') or 'unknown'}:{event.get('code') or 'unknown'}"
        )
    if not _excel_recalculation_unknown(observation):
        return issues
    for artifact in (observation or {}).get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        recalc = artifact.get("excel_recalculation") or {}
        if recalc.get("status") == "validation_failed" and artifact.get("new_chart_axis_reference_issues"):
            continue
        if recalc.get("status") in {"available", "not_needed"}:
            continue
        issues.append(
            "excel_recalculation_unknown:"
            f"{artifact.get('name') or 'unknown'}:"
            f"{recalc.get('reason') or recalc.get('status') or 'not_attempted'}"
        )
    return issues or ([] if any(a.get("new_chart_axis_reference_issues") for a in (observation or {}).get("artifacts") or [])
                      else ["excel_recalculation_unknown"])


def _dispatch_decision(observation: dict[str, Any] | None) -> str:
    execution = (observation or {}).get("execution") or {}
    return dispatch_execution_event(execution.get("execution_event"))


def _excel_recalculation_unknown(observation: dict[str, Any] | None) -> bool:
    """Evidence availability is independent from whether it blocks submission."""
    if not isinstance(observation, dict):
        return False
    if observation.get("excel_recalculation_mode") == "required":
        return _required_excel_recalculation_unknown(observation)
    if observation.get("excel_recalculation_mode") != "auto":
        return False
    return any(
        item.get("kind") == "workbook" and item.get("readable")
        and (item.get("excel_recalculation") or {}).get("status") not in {"available", "not_needed"}
        for item in observation.get("artifacts") or []
    )


def _host_recalculation_receipt_complete(receipt: Any) -> tuple[bool, str]:
    """Require a complete, same-session evidence record before reuse."""

    if not isinstance(receipt, dict):
        return False, "missing_receipt"
    if receipt.get("schema_version") != "dataflow.processing.excel_recalculation_receipt.v2":
        return False, "unsupported_receipt_schema"
    if receipt.get("candidate_saved") is not True:
        return False, "candidate_not_saved"
    if receipt.get("coverage_complete") is not True:
        return False, "coverage_incomplete"
    status = str(receipt.get("status") or "")
    if status == "not_needed":
        if receipt.get("calculation_required") is False and str(
            (receipt.get("input_baseline") or {}).get("status") or ""
        ) == "not_needed":
            return True, ""
        return False, "not_needed_receipt_missing_explicit_scope"
    if status != "available":
        return False, "receipt_not_available"
    candidate_calculation = receipt.get("candidate_calculation") or {}
    baseline = receipt.get("input_baseline") or {}
    baseline_calculation = baseline.get("calculation") or {}
    if str(baseline.get("status") or "") != "available":
        return False, "input_baseline_not_available"
    if not calculation_pass_complete(candidate_calculation):
        return False, "candidate_calculation_not_done"
    if not calculation_pass_complete(baseline_calculation):
        return False, "input_calculation_not_done"
    if receipt.get("scan_truncated") or baseline.get("scan_truncated"):
        return False, "formula_scan_truncated"
    if receipt.get("error_cells_truncated") or baseline.get("error_cells_truncated"):
        return False, "error_comparison_truncated"
    if not baseline.get("artifact_sha256"):
        return False, "input_baseline_identity_missing"
    return True, ""


def _review_advisories(observation: dict[str, Any] | None) -> list[str]:
    """Return observable but non-authoritative review hints.

    These facts can help the model inspect its own work, but none can prove the
    public business answer wrong and therefore none can block submission.
    """

    if not isinstance(observation, dict):
        return []
    advisories: list[str] = []
    if observation.get("revision_scope_conformance") is False:
        advisories.append("revision_focus_divergence:changed_cells_outside_prior_failed_outputs")
    for risk in _preservation_risks(observation):
        advisories.append(
            f"preservation_risk:{risk.get('cell') or 'unknown'}:{risk.get('code') or 'unknown'}"
        )
    for risk in _scope_review_risks(observation):
        advisories.append(
            f"scope_divergence:{risk.get('cell') or 'unknown'}:{risk.get('code') or 'unknown'}"
        )
    for cell in (observation.get("formula_error_obligations") or {}).get(
        "unresolved_cells"
    ) or []:
        advisories.append(f"model_declared_formula_target_unresolved:{cell}")
    for violation in observation.get("declared_preserve_violations") or []:
        if isinstance(violation, dict):
            advisories.append(
                f"model_declared_preserve_divergence:{violation.get('cell') or 'unknown'}"
            )
    for item in (observation.get("declared_effect_observation") or {}).get(
        "mismatches"
    ) or []:
        if isinstance(item, dict):
            advisories.append(
                f"declared_effect_divergence:{item.get('cell') or 'unknown'}:{item.get('code') or 'unknown'}"
            )
    for item in (observation.get("write_scope_reconciliation") or {}).get(
        "issues"
    ) or []:
        if isinstance(item, dict):
            locator = item.get("cell") or item.get("range") or "unknown"
            advisories.append(
                f"scope_hint_divergence:{locator}:{item.get('code') or 'unknown'}"
            )
    return list(dict.fromkeys(advisories))


def _candidate_workbook_evidence_summary(
    observation: dict[str, Any] | None,
) -> dict[str, Any]:
    """Persist compact objective workbook evidence for later offline audits."""

    artifacts: list[dict[str, Any]] = []
    for artifact in (observation or {}).get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        workbook_diff = artifact.get("workbook_diff") or {}
        risks = [
            item
            for item in workbook_diff.get("preservation_risks") or []
            if isinstance(item, dict)
        ]
        artifacts.append(
            {
                "name": str(artifact.get("name") or ""),
                "changed_cell_count": workbook_diff.get("changed_cell_count"),
                "formula_change_count": workbook_diff.get("formula_change_count"),
                "scan_truncated": bool(workbook_diff.get("scan_truncated")),
                "formula_topology_delta": dict(
                    workbook_diff.get("formula_topology_delta") or {}
                ),
                "high_impact_change_count": len(risks),
                "high_impact_changes": risks[:20],
                "high_impact_changes_truncated": bool(
                    workbook_diff.get("preservation_risks_truncated")
                    or len(risks) > 20
                ),
            }
        )
    return {
        "schema_version": "dataflow.processing.candidate_workbook_evidence.v1",
        "artifacts": artifacts,
        "authority": "objective_candidate_audit_facts_not_model_context",
    }


def _candidate_evidence_status(observation: dict[str, Any]) -> str:
    if _dispatch_decision(observation) in {
        "recover_locally", "fail_harness", "pause_external", "pause_diagnosis"
    }:
        return "infrastructure_unknown"
    if _factual_blockers(observation):
        return "failed"
    if _required_excel_recalculation_unknown(observation):
        return "infrastructure_unknown"
    if _excel_recalculation_unknown(observation):
        return "calculation_unverified"
    return "verified" if _execution_verified(observation) else "failed"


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
) -> list[dict[str, Any]]:
    """Backward-compatible view of the detailed preserve grounding result."""

    grounded, _ = _ground_declared_preserve_ranges_detailed(
        workspace_root,
        task_contract,
        max_cells=max_cells,
    )
    return grounded


def _workbook_files(workspace_root: Path) -> list[Path]:
    return sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file()
        and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )


def _resolve_contract_workbook(
    workbooks: list[Path],
    raw_name: Any,
    *,
    prefix: str,
    issues: list[str],
) -> Path | None:
    """Resolve an explicit workbook or a uniquely determined input file."""

    if raw_name is not None:
        if not isinstance(raw_name, str) or not raw_name.strip():
            issues.append(f"{prefix}_workbook_invalid_type")
            return None
        requested = raw_name.strip()
        if Path(requested).name != requested or requested in {".", ".."}:
            issues.append(f"{prefix}_workbook_must_be_basename")
            return None
        matches = [
            path for path in workbooks
            if path.name.casefold() == requested.casefold()
        ]
        if len(matches) != 1:
            issues.append(
                f"{prefix}_workbook_"
                + ("not_found" if not matches else "ambiguous")
            )
            return None
        return matches[0]
    if len(workbooks) == 1:
        return workbooks[0]
    issues.append(f"{prefix}_workbook_required_for_multiple_inputs")
    return None


def _task_contract_shape_warnings(value: Any) -> list[str]:
    """Describe malformed advisory metadata without rejecting its script."""

    if value is None:
        return []
    if not isinstance(value, dict):
        return ["task_contract_invalid_type"]
    warnings: list[str] = []
    allowed = {
        "explicit_constraints",
        "write_targets",
        "formula_error_targets",
        "preserve_targets",
        "search_hint_decisions",
        "unresolved",
    }
    for key in sorted(set(value) - allowed, key=str):
        warnings.append(f"task_contract_unknown_field:{key}")
    for key in (
        "write_targets",
        "formula_error_targets",
        "preserve_targets",
        "search_hint_decisions",
    ):
        if key in value and not isinstance(value.get(key), list):
            warnings.append(f"task_contract_{key}_invalid_type")
    for key in ("explicit_constraints", "unresolved"):
        if key in value and not isinstance(value.get(key), list):
            warnings.append(f"task_contract_{key}_invalid_type")
    return warnings[:40]


def _contract_source_quote_warnings(
    contract: dict[str, Any],
    *,
    public_task: str,
) -> list[str]:
    """Check only literal provenance of optional model quotes.

    A quote match proves that the text was present in the task. It does not
    prove that the model selected the correct range, so mismatches remain
    advisory metadata and never become a blocker.
    """

    if not isinstance(contract, dict):
        return []
    task = str(public_task or "").replace("\r\n", "\n").replace("\r", "\n")
    warnings: list[str] = []
    for field_name in ("write_targets", "preserve_targets", "formula_error_targets"):
        raw_targets = contract.get(field_name)
        if not isinstance(raw_targets, list):
            continue
        for index, target in enumerate(raw_targets):
            if not isinstance(target, dict):
                continue
            quote = target.get("source_quote")
            if quote in (None, ""):
                continue
            if not isinstance(quote, str):
                continue
            normalized_quote = quote.replace("\r\n", "\n").replace("\r", "\n")
            if not task:
                warnings.append(
                    f"{field_name}_source_quote_unverified_no_public_task:{index + 1}"
                )
            elif normalized_quote not in task:
                warnings.append(
                    f"{field_name}_source_quote_not_found:{index + 1}"
                )
    return warnings[:40]


def _workbook_sheet_names(path: Path) -> list[str]:
    try:
        workbook = load_workbook(
            path,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
    except Exception:
        return []
    try:
        return [str(name) for name in workbook.sheetnames]
    finally:
        workbook.close()


def _ground_declared_preserve_ranges_detailed(
    workspace_root: Path,
    task_contract: dict[str, Any] | None,
    *,
    max_cells: int = 20_000,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Ground typed multi-file/multi-sheet preserves without semantic guesses."""

    if not isinstance(task_contract, dict):
        return [], []
    preserve_targets = task_contract.get("preserve_targets")
    if not isinstance(preserve_targets, list):
        return [], []
    workbooks = _workbook_files(workspace_root)
    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    cell_total = 0
    sheet_cache: dict[str, list[str]] = {}
    for index, target in enumerate(preserve_targets):
        prefix = f"preserve_target_{index + 1}"
        if isinstance(target, dict):
            unknown = sorted(
                set(target)
                - {"workbook", "sheet", "range", "facets", "source_quote", "reason"},
                key=str,
            )
            if unknown:
                issues.append(f"{prefix}_unknown_fields:{','.join(map(str, unknown))}")
            workbook_path = _resolve_contract_workbook(
                workbooks,
                target.get("workbook"),
                prefix=prefix,
                issues=issues,
            )
            sheet = target.get("sheet")
            if not isinstance(sheet, str) or not sheet.strip():
                issues.append(f"{prefix}_sheet_invalid_type")
                continue
            if workbook_path is None:
                continue
            cache_key = str(workbook_path).casefold()
            sheet_names = sheet_cache.setdefault(
                cache_key,
                _workbook_sheet_names(workbook_path),
            )
            resolved_sheet, resolution = _resolve_sheet_identity(
                sheet_names,
                sheet,
            )
            if resolved_sheet is None:
                issues.append(f"{prefix}_sheet_{resolution}")
                continue
            coordinate = str(target.get("range") or "").strip().replace("$", "").upper()
            if not _BARE_A1_RANGE_RE.fullmatch(coordinate):
                issues.append(f"{prefix}_range_not_exact_a1")
                continue
            try:
                min_col, min_row, max_col, max_row = range_boundaries(coordinate)
            except ValueError:
                issues.append(f"{prefix}_range_not_exact_a1")
                continue
            facets = target.get("facets", ["value", "formula", "style"])
            if not isinstance(facets, list) or any(
                not isinstance(item, str) or item not in {"value", "formula", "style"}
                for item in facets
            ):
                issues.append(f"{prefix}_facets_invalid")
                continue
            quote = target.get("source_quote", "")
            if quote is not None and not isinstance(quote, str):
                issues.append(f"{prefix}_source_quote_invalid_type")
                quote = ""
            count = (max_col - min_col + 1) * (max_row - min_row + 1)
            if count <= 0 or cell_total + count > max_cells:
                issues.append(f"{prefix}_cell_limit_exceeded")
                continue
            cell_total += count
            grounded.append({
                "workbook": workbook_path.name,
                "sheet": resolved_sheet,
                "range": coordinate,
                "facets": list(facets),
                "source_quote": _bounded_text(quote, 240) if quote else "",
                "reason": _bounded_text(target.get("reason"), 240),
                "authority": "exact_model_declared_preserve_range",
                "sheet_resolution": resolution,
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
            })
            continue
        if not isinstance(target, str):
            issues.append(f"{prefix}_not_string_or_object")
            continue
        # Legacy prose/range declarations remain deliberately conservative:
        # bare coordinates are grounded only when one workbook and one sheet
        # make the binding unique. Typed objects are the multi-sheet path.
        if len(workbooks) != 1:
            issues.append(f"{prefix}_legacy_text_requires_one_workbook_and_sheet")
            continue
        sheet_names = sheet_cache.setdefault(
            str(workbooks[0]).casefold(),
            _workbook_sheet_names(workbooks[0]),
        )
        if len(sheet_names) != 1:
            issues.append(f"{prefix}_legacy_text_requires_one_workbook_and_sheet")
            continue
        sheet_name = sheet_names[0]
        for match in _BARE_A1_RANGE_RE.finditer(target):
            coordinate = match.group("range").replace("$", "").upper()
            try:
                min_col, min_row, max_col, max_row = range_boundaries(coordinate)
            except ValueError:
                continue
            count = (max_col - min_col + 1) * (max_row - min_row + 1)
            if count <= 0 or cell_total + count > max_cells:
                issues.append(f"{prefix}_cell_limit_exceeded")
                continue
            cell_total += count
            grounded.append({
                "workbook": workbooks[0].name,
                "sheet": sheet_name,
                "range": coordinate,
                "source_text": _bounded_text(target, 240),
                "source_quote": "",
                "authority": "exact_model_declared_preserve_range",
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
            })
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in grounded:
        key = (
            item["workbook"].casefold(),
            item["sheet"].casefold(),
            item["range"].casefold(),
        )
        unique.setdefault(key, item)
    return list(unique.values()), issues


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
    record = _trusted_inspection_record(
        workbook=workbook_name,
        sheet=sheet,
        coordinate=coordinate,
    )
    return record


def _trusted_inspection_record(
    *,
    workbook: str,
    sheet: str,
    coordinate: str,
) -> dict[str, Any] | None:
    """Normalize a range already returned by the workbook inspection tool."""

    workbook_name = Path(str(workbook or "")).name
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
    if not workbook_name or not sheet_name:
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
    workbooks = _workbook_files(workspace_root)
    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    sheet_cache: dict[str, list[str]] = {}
    for index, raw in enumerate(raw_targets):
        prefix = f"write_target_{index + 1}"
        if not isinstance(raw, dict):
            issues.append(f"{prefix}_not_an_object")
            continue
        unknown = sorted(
            set(raw)
            - {
                "workbook",
                "sheet",
                "range",
                "reason",
                "status",
                "change_mode",
                "source_quote",
            },
            key=str,
        )
        if unknown:
            issues.append(f"{prefix}_unknown_fields:{','.join(map(str, unknown))}")
        mode = str(raw.get("change_mode") or "").strip().casefold()
        if mode not in _DECLARED_CHANGE_MODES:
            issues.append(f"{prefix}_missing_or_invalid_change_mode")
            continue
        workbook_path = _resolve_contract_workbook(
            workbooks,
            raw.get("workbook"),
            prefix=prefix,
            issues=issues,
        )
        if workbook_path is None:
            continue
        workbook_key = str(workbook_path).casefold()
        if workbook_key not in sheet_cache:
            sheet_cache[workbook_key] = _workbook_sheet_names(workbook_path)
        sheet_names = sheet_cache[workbook_key]
        requested_sheet = raw.get("sheet")
        if not isinstance(requested_sheet, str) or not requested_sheet.strip():
            issues.append(f"{prefix}_sheet_invalid_type")
            continue
        sheet_name, sheet_resolution = _resolve_sheet_identity(
            sheet_names,
            requested_sheet,
        )
        if sheet_name is None:
            if mode in {"create", "structure"} and requested_sheet.strip() and sheet_resolution == "not_found":
                sheet_name = requested_sheet
            else:
                issues.append(f"{prefix}_sheet_{sheet_resolution}")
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
        source_quote = raw.get("source_quote", "")
        if source_quote is not None and not isinstance(source_quote, str):
            issues.append(f"{prefix}_source_quote_invalid_type")
            source_quote = ""
        grounded.append(
            {
                "workbook": workbook_path.name,
                "sheet": sheet_name,
                "range": coordinate,
                "change_mode": mode,
                "status": str(raw.get("status") or "candidate").strip().casefold(),
                "reason": _bounded_text(raw.get("reason"), 300),
                "source_quote": _bounded_text(source_quote, 240) if source_quote else "",
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "model_declared_expected_effect_not_task_semantics",
                "sheet_resolution": sheet_resolution,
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
    workbooks = _workbook_files(workspace_root)
    grounded: list[dict[str, Any]] = []
    issues: list[str] = []
    cell_total = 0
    sheet_cache: dict[str, list[str]] = {}
    for index, raw in enumerate(raw_targets[:80]):
        prefix = f"formula_error_target_{index + 1}"
        if not isinstance(raw, dict):
            issues.append(f"{prefix}_not_an_object")
            continue
        unknown = sorted(
            set(raw) - {"workbook", "sheet", "range", "reason", "source_quote"},
            key=str,
        )
        if unknown:
            issues.append(f"{prefix}_unknown_fields:{','.join(map(str, unknown))}")
        workbook_path = _resolve_contract_workbook(
            workbooks,
            raw.get("workbook"),
            prefix=prefix,
            issues=issues,
        )
        if workbook_path is None:
            continue
        workbook_key = str(workbook_path).casefold()
        if workbook_key not in sheet_cache:
            sheet_cache[workbook_key] = _workbook_sheet_names(workbook_path)
        sheet_names = sheet_cache[workbook_key]
        requested_sheet = raw.get("sheet")
        if not isinstance(requested_sheet, str) or not requested_sheet.strip():
            issues.append(f"{prefix}_sheet_invalid_type")
            continue
        sheet_name, sheet_resolution = _resolve_sheet_identity(
            sheet_names,
            requested_sheet,
        )
        if sheet_name is None:
            issues.append(f"{prefix}_sheet_{sheet_resolution}")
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
        source_quote = raw.get("source_quote", "")
        if source_quote is not None and not isinstance(source_quote, str):
            issues.append(f"{prefix}_source_quote_invalid_type")
            source_quote = ""
        grounded.append(
            {
                "workbook": workbook_path.name,
                "sheet": sheet_name,
                "range": coordinate,
                "reason": _bounded_text(reason, 400),
                "source_quote": _bounded_text(source_quote, 240) if source_quote else "",
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "model_declared_existing_formula_error_obligation",
                "sheet_resolution": sheet_resolution,
            }
        )
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for item in grounded:
        key = (
            str(item["workbook"]).casefold(),
            str(item["sheet"]).casefold(),
            str(item["range"]).casefold(),
        )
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
        source_path = _select_source_workbook(source_workbooks, candidate_path, (artifact.get('workbook_operations') or {}).get('source'))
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
                target_workbook = str(target.get("workbook") or "").strip()
                if (
                    target_workbook
                    and target_workbook.casefold() != source_path.name.casefold()
                ):
                    continue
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
                        cell_id = f"{sheet_name}!{get_column_letter(column)}{row}"
                        source_errors.add(cell_id)
                        edits = (artifact.get("executed_structure_plan") or {}).get(source_path.name, [])
                        relocated = relocate_cell_id(cell_id, edits)
                        candidate_markers = _formula_error_markers(
                            candidate_sheet[relocated.rsplit("!", 1)[1]].value
                            if relocated else None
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
    """Ground exact public-profile ranges without changing advisory status."""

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
        sheet_names = [str(name) for name in workbook.sheetnames]
    finally:
        workbook.close()

    grounded: list[dict[str, Any]] = []
    for raw in raw_hints[:80]:
        if not isinstance(raw, dict):
            continue
        requested_sheet = raw.get("sheet")
        if not isinstance(requested_sheet, str) or not requested_sheet.strip():
            continue
        sheet_name, sheet_resolution = _resolve_sheet_identity(
            sheet_names,
            requested_sheet,
        )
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
                "source": "public_workbook_profile",
                "min_col": min_col,
                "min_row": min_row,
                "max_col": max_col,
                "max_row": max_row,
                "authority": "advisory_search_hint_not_task_semantics",
                "sheet_resolution": sheet_resolution,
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
        sheet_names = [str(name) for name in workbook.sheetnames]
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
        requested_sheet = raw.get("sheet")
        if not isinstance(requested_sheet, str) or not requested_sheet.strip():
            issues.append(f"{prefix}_sheet_invalid_type")
            continue
        sheet_name, sheet_resolution = _resolve_sheet_identity(
            sheet_names,
            requested_sheet,
        )
        if sheet_name is None:
            issues.append(f"{prefix}_sheet_{sheet_resolution}")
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
                "sheet_resolution": sheet_resolution,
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


def _contract_target_keys(
    targets: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
) -> set[tuple[str, str, str, str, str]]:
    """Return stable identity keys for declaration conflict/delta reporting."""

    result: set[tuple[str, str, str, str, str]] = set()
    for target in targets or ():
        if not isinstance(target, dict):
            continue
        result.add(
            (
                str(target.get("workbook") or "").casefold(),
                str(target.get("sheet") or "").casefold(),
                str(target.get("range") or "").casefold(),
                str(target.get("change_mode") or "").casefold(),
                str(target.get("decision") or "").casefold(),
            )
        )
    return result


def _contract_target_key_without_mode(
    target: dict[str, Any],
) -> tuple[str, str, str]:
    return (
        str(target.get("workbook") or "").casefold(),
        str(target.get("sheet") or "").casefold(),
        str(target.get("range") or "").casefold(),
    )


def _contract_observations(
    observation: dict[str, Any],
    *,
    previous_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build bounded, advisory facts linking a candidate to its declaration.

    This report describes provenance and observed differences only. It is
    intentionally excluded from factual blockers and candidate ranking; a
    model may correct a declaration after seeing the facts, and the next
    candidate receives a new snapshot rather than mutating this one.
    """

    snapshot = observation.get("contract_snapshot")
    snapshot = snapshot if isinstance(snapshot, dict) else {}
    previous = previous_snapshot if isinstance(previous_snapshot, dict) else {}
    write_targets = [
        item for item in snapshot.get("write_targets") or [] if isinstance(item, dict)
    ]
    preserve_targets = [
        item for item in snapshot.get("preserve_targets") or [] if isinstance(item, dict)
    ]
    formula_targets = [
        item
        for item in snapshot.get("formula_error_targets") or []
        if isinstance(item, dict)
    ]
    all_targets = [*write_targets, *preserve_targets, *formula_targets]
    source_quotes: list[dict[str, Any]] = []
    for category, targets in (
        ("write", write_targets),
        ("preserve", preserve_targets),
        ("formula_error", formula_targets),
    ):
        for target in targets:
            quote = str(target.get("source_quote") or "")
            if not quote:
                continue
            source_quotes.append(
                {
                    "category": category,
                    "workbook": str(target.get("workbook") or ""),
                    "sheet": str(target.get("sheet") or ""),
                    "range": str(target.get("range") or ""),
                    "quote": _bounded_text(quote, 240),
                }
            )

    previous_write = [
        item for item in previous.get("write_targets") or [] if isinstance(item, dict)
    ]
    current_write_keys = _contract_target_keys(write_targets)
    previous_write_keys = _contract_target_keys(previous_write)
    current_by_location = {
        _contract_target_key_without_mode(item): item for item in write_targets
    }
    previous_by_location = {
        _contract_target_key_without_mode(item): item for item in previous_write
    }
    added_keys = current_write_keys - previous_write_keys
    removed_keys = previous_write_keys - current_write_keys
    replaced: list[dict[str, Any]] = []
    for location in sorted(
        set(current_by_location) & set(previous_by_location),
        key=str,
    ):
        old = previous_by_location[location]
        new = current_by_location[location]
        old_mode = str(old.get("change_mode") or old.get("decision") or "")
        new_mode = str(new.get("change_mode") or new.get("decision") or "")
        if old_mode.casefold() == new_mode.casefold():
            continue
        replaced.append(
            {
                "before": _public_range_record(old),
                "after": _public_range_record(new),
            }
        )

    def _records_for_keys(
        keys: set[tuple[str, str, str, str, str]],
        records: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        return [
            _public_range_record(item)
            for item in records
            if (
                str(item.get("workbook") or "").casefold(),
                str(item.get("sheet") or "").casefold(),
                str(item.get("range") or "").casefold(),
                str(item.get("change_mode") or "").casefold(),
                str(item.get("decision") or "").casefold(),
            ) in keys
        ]

    violations = [
        item
        for item in observation.get("declared_preserve_violations") or []
        if isinstance(item, dict)
    ]
    def _changed_facets(item: dict[str, Any]) -> list[str]:
        declared = item.get("changed_facets")
        if isinstance(declared, list):
            return [
                str(facet)
                for facet in declared
                if str(facet) in {"value", "formula", "style"}
            ]
        return [
            facet
            for facet, flag in (
                ("value", item.get("value_changed")),
                ("formula", item.get("formula_changed")),
                ("style", item.get("style_changed")),
            )
            if bool(flag)
        ]

    # Keep the private raw violation list separately for audit.  The
    # contract-observation channel uses one stable public vocabulary instead
    # of exposing the probe's three boolean implementation fields.
    violation_records = []
    for item in violations[:8]:
        facets = _changed_facets(item)
        record = {
            key: item[key]
            for key in (
                "workbook",
                "cell",
                "declared_range",
                "before",
                "after",
            )
            if key in item
        }
        record["changed_facets"] = facets
        record["reason"] = str(
            item.get("reason")
            or item.get("code")
            or "model_declared_preserve_range_changed"
        )
        violation_records.append(record)
    warnings = [
        str(item)
        for item in [
            *(snapshot.get("preserve_issues") or []),
            *(snapshot.get("write_issues") or []),
            *(snapshot.get("formula_error_issues") or []),
            *(snapshot.get("contract_warnings") or []),
            *(snapshot.get("hint_issues") or []),
        ]
        if str(item)
    ]
    unique_warnings = list(dict.fromkeys(warnings))
    has_contract_issues = bool(
        snapshot.get("preserve_issues")
        or snapshot.get("write_issues")
        or snapshot.get("formula_error_issues")
        or snapshot.get("contract_warnings")
        or snapshot.get("hint_issues")
    )
    status = "unbound"
    if all_targets:
        status = "complete"
        if has_contract_issues or not snapshot.get("write_contract_complete", True):
            status = "partial"
    elif has_contract_issues:
        # An explicit declaration with malformed/unresolved metadata is not a
        # successful clear.  Keep the distinction visible so a model can
        # correct its declaration without the receipt claiming that no
        # contract was supplied.
        status = "partial"
    elif snapshot.get("revision", 0):
        status = "cleared"

    result: dict[str, Any] = {
        "schema_version": "dataflow.processing.contract_observations.v1",
        "status": status,
        "candidate_id": str(observation.get("candidate_id") or ""),
        "contract_revision": int(snapshot.get("revision") or 0),
        "declaration": {
            "write_targets": [
                _public_range_record(item) for item in write_targets[:12]
            ],
            "preserve_targets": [
                _public_range_record(item) for item in preserve_targets[:12]
            ],
            "formula_error_targets": [
                _public_range_record(item) for item in formula_targets[:8]
            ],
            "target_counts": {
                "write": len(write_targets),
                "preserve": len(preserve_targets),
                "formula_error": len(formula_targets),
            },
        },
        "source_quotes": source_quotes[:12],
        "source_quotes_truncated": len(source_quotes) > 12,
        "preserve_changes": {
            "count": len(violations),
            "samples": violation_records,
            "truncated": len(violations) > len(violation_records),
            "unknown_cells_are_not_reported_as_blank": True,
        },
        "declaration_delta": {
            "added_write_targets": _records_for_keys(added_keys, write_targets)[:12],
            "removed_write_targets": _records_for_keys(removed_keys, previous_write)[:12],
            "replaced_write_targets": replaced[:8],
            "added_count": len(added_keys),
            "removed_count": len(removed_keys),
            "replaced_count": len(replaced),
        },
        "warnings": unique_warnings[:40],
        "warnings_truncated": len(unique_warnings) > 40,
        "authority": (
            "advisory_provenance_and_observed_diff_only; does_not_judge_business_"
            "correctness_or_authorize_writes"
        ),
    }
    return result


def _range_records_overlap(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return bool(
        _range_records_same_workbook(left, right)
        and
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
        _range_records_same_workbook(left, right)
        and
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
        _range_records_same_workbook(outer, inner)
        and
        str(outer.get("sheet") or "").casefold()
        == str(inner.get("sheet") or "").casefold()
        and int(outer.get("min_col") or 0) <= int(inner.get("min_col") or 0)
        and int(outer.get("min_row") or 0) <= int(inner.get("min_row") or 0)
        and int(outer.get("max_col") or 0) >= int(inner.get("max_col") or 0)
        and int(outer.get("max_row") or 0) >= int(inner.get("max_row") or 0)
    )


def _range_records_same_workbook(
    left: dict[str, Any],
    right: dict[str, Any],
) -> bool:
    """Treat an omitted workbook as unknown, never as a cross-file match."""

    return _same_workbook_name(left.get("workbook"), right.get("workbook"))


def _same_workbook_name(left: Any, right: Any) -> bool:
    """Compare workbook identities by basename, with omission as wildcard.

    Contracts and diff records intentionally expose only basenames.  Accepting
    a path from an older private record is harmless because only its basename
    participates in the comparison; an omitted name remains unknown rather
    than becoming evidence of a cross-file match.
    """

    left_name = Path(str(left or "")).name.casefold()
    right_name = Path(str(right or "")).name.casefold()
    return not left_name or not right_name or left_name == right_name


def _scope_evidence_range(raw: dict[str, Any]) -> dict[str, Any] | None:
    raw_sheet = raw.get("sheet")
    raw_range = raw.get("range")
    if not isinstance(raw_sheet, str) or not raw_sheet.strip():
        return None
    if not isinstance(raw_range, str):
        return None
    sheet = raw_sheet
    coordinate = raw_range.strip().replace("$", "").upper()
    if not _BARE_A1_RANGE_RE.fullmatch(coordinate):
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

    required_locations = sorted(
        {
            (
                Path(str(item.get("workbook") or "")).name,
                str(item.get("cell") or ""),
            )
            for item in scope_risks
            if str(item.get("cell") or "")
        },
        key=lambda value: (str(value[0]).casefold(), str(value[1]).casefold()),
    )
    required_cells = [cell for _workbook, cell in required_locations]
    if not scope_risks:
        return {
            "valid": True,
            "required_risk_cells": [],
            "required_risk_locations": [],
            "evidence": [],
            "issues": [],
        }
    if not isinstance(raw_evidence, list) or not raw_evidence:
        return {
            "valid": False,
            "required_risk_cells": required_cells,
            "required_risk_locations": [
                {"workbook": workbook, "cell": cell}
                for workbook, cell in required_locations
            ],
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

    uncovered_locations = [
        (workbook, cell)
        for workbook, cell in required_locations
        if not any(
            _declared_target_contains_cell(item, cell, workbook=workbook)
            for item in grounded
        )
    ]
    uncovered = [cell for _workbook, cell in uncovered_locations]
    if uncovered:
        issues.append("scope_risk_cells_not_covered:" + ",".join(uncovered[:40]))
    return {
        "valid": bool(grounded and not issues),
        "required_risk_cells": required_cells,
        "required_risk_locations": [
            {"workbook": workbook, "cell": cell}
            for workbook, cell in required_locations
        ],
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
        "workbook": str(left.get("workbook") or right.get("workbook") or ""),
        "sheet": str(left.get("sheet") or ""),
        "range": start if start == end else f"{start}:{end}",
        "model_range": str(left.get("range") or ""),
        "harness_range": str(right.get("range") or ""),
        "authority": "model_profile_consensus_locator_not_mandatory_write",
    }


def _observed_change_samples(observation: dict[str, Any]) -> list[dict[str, Any]]:
    """Return changed-cell samples with their source workbook identity.

    A cell coordinate is only unique inside one workbook.  Older diff records
    did not carry that identity, so the artifact/source name is used as a
    bounded compatibility fallback instead of guessing a cross-file match.
    """

    result: list[dict[str, Any]] = []
    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        diff = artifact.get("workbook_diff") or {}
        workbook = _artifact_source_name(artifact)
        for change in diff.get("changed_cells") or []:
            if not isinstance(change, dict):
                continue
            public = dict(change)
            if workbook and not public.get("workbook"):
                public["workbook"] = workbook
            result.append(public)
    return result


def _artifact_source_name(artifact: dict[str, Any]) -> str:
    """Return the source workbook name associated with one candidate artifact."""

    diff = artifact.get("workbook_diff") or {}
    operations = artifact.get("workbook_operations") or {}
    for value in (
        diff.get("source"),
        operations.get("source"),
        artifact.get("source_workbook"),
        artifact.get("name"),
    ):
        if isinstance(value, str) and value.strip():
            return Path(value).name
    return ""


def _range_observed_change_count(
    observation: dict[str, Any],
    target: dict[str, Any],
) -> int:
    count, complete = _range_observed_change_coverage(observation, target)
    if complete:
        return count
    return sum(
        1
        for change in _observed_change_samples(observation)
        if _declared_target_contains_cell(
            target,
            str(change.get("cell") or ""),
            workbook=change.get("workbook"),
        )
    )


def _range_observed_change_coverage(
    observation: dict[str, Any],
    target: dict[str, Any],
) -> tuple[int, bool]:
    """Return an exact target-range change count only for a complete diff scan."""

    count = 0
    workbook_count = 0
    matched_workbook_count = 0
    target_workbook = str(target.get("workbook") or "")
    scans_complete = True
    for artifact in observation.get("artifacts") or []:
        if not isinstance(artifact, dict) or artifact.get("kind") != "workbook":
            continue
        artifact_workbook = _artifact_source_name(artifact)
        if target_workbook and artifact_workbook and not _same_workbook_name(
            target_workbook, artifact_workbook
        ):
            continue
        workbook_count += 1
        diff = artifact.get("workbook_diff") or {}
        scope_scan = diff.get("write_scope_scan") or {}
        matched = False
        for item in scope_scan.get("range_hit_counts") or []:
            if not isinstance(item, dict):
                continue
            if (
                _range_records_same_workbook(item, target)
                and str(item.get("sheet") or "").casefold()
                == str(target.get("sheet") or "").casefold()
                and str(item.get("range") or "").casefold()
                == str(target.get("range") or "").casefold()
            ):
                count += int(item.get("changed_cell_count") or 0)
                matched = True
        if matched:
            matched_workbook_count += 1
            scans_complete = bool(scans_complete and scope_scan.get("scan_complete"))
    return count, bool(
        workbook_count
        and matched_workbook_count == workbook_count
        and scans_complete
    )


def _scope_review_risk(
    change: dict[str, Any],
    *,
    declared_targets: list[dict[str, Any]],
    harness_hints: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return a factual model/profile divergence worth one same-model review."""

    if not harness_hints or change.get("change_kind") == "calculation_output":
        return None
    cell = str(change.get("cell") or "")
    workbook = str(change.get("workbook") or "")
    if not cell:
        return None
    model_matches = [
        target
        for target in declared_targets
        if _declared_target_contains_cell(target, cell, workbook=workbook)
    ]
    hint_matches = [
        hint
        for hint in harness_hints
        if _declared_target_contains_cell(hint, cell, workbook=workbook)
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
        "workbook": workbook,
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
    seen_review_cells: set[tuple[str, str, str]] = set()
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
            str(risk.get("workbook") or "").casefold(),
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
                    "authority": "unreviewed_advisory_locator",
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
            str(item.get("workbook") or "").casefold(),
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
                str(item.get("workbook") or "").casefold(),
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
                _declared_target_contains_cell(
                    scope,
                    str(change.get("cell") or ""),
                    workbook=change.get("workbook"),
                )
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
            "union_is_a_search_envelope_not_a_business_answer; intersection_is_a_consensus_"
            "locator_not_a_mandatory_write; harness_hints_never_require_disposition"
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
            # Data Table output values can change through calculation without
            # a direct write. Keep the exact diff visible, but it is not proof
            # that the model contradicted a declared write shape.
            if change.get("change_kind") == "calculation_output":
                continue
            cell = str(change.get("cell") or "")
            matching_targets = [
                target
                for target in declared_targets
                if _declared_target_contains_cell(
                    target,
                    cell,
                    workbook=change.get("workbook"),
                )
            ]
            if not matching_targets:
                matching_hints = [
                    hint
                    for hint in harness_hints
                    if _declared_target_contains_cell(
                        hint,
                        cell,
                        workbook=change.get("workbook"),
                    )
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


def _declared_target_contains_cell(
    target: dict[str, Any],
    cell: str,
    *,
    workbook: Any = None,
) -> bool:
    """Return whether a declared range contains a cell in the same workbook."""

    if workbook is not None and not _same_workbook_name(
        target.get("workbook"), workbook
    ):
        return False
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
    Formula-frontier signals are advisory and therefore do not participate in
    this confirmation path.
    """

    risk_locations = sorted(
        {
            (
                Path(str(item.get("workbook") or "")).name,
                str(item.get("cell") or ""),
            )
            for item in [
                *_preservation_risks(observation),
                *_scope_review_risks(observation),
            ]
            if str(item.get("cell") or "")
        },
        key=lambda value: (str(value[0]).casefold(), str(value[1]).casefold()),
    )
    if not risk_locations:
        return ""
    evidence: list[str] = []
    for workbook, cell in risk_locations:
        matching = [
            item
            for item in declared_targets
            if _declared_target_contains_cell(item, cell, workbook=workbook)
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
        "workbook": str(change.get("workbook") or ""),
        "cell": str(change.get("cell") or ""),
        "before": change.get("before"),
        "after": change.get("after"),
        "value_changed": bool(change.get("value_changed")),
        "style_changed": bool(change.get("style_changed")),
        "expected_modes": expected_modes,
        "change_kind": change.get("change_kind", "unspecified"),
        "change_origin": "not_attributed",
        "authority": "output_difference_vs_declaration_not_proof_of_direct_write",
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
            declared_workbook = str(item.get("workbook") or "").strip()
            if (
                declared_workbook
                and declared_workbook.casefold() != source.name.casefold()
            ):
                continue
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
                    facets = set(item.get("facets", ["value", "formula", "style"]))
                    before_formula = before.data_type == "f"
                    after_formula = after.data_type == "f"
                    formula_changed = "formula" in facets and (
                        before_formula != after_formula or (
                            before_formula and _comparable_cell_value(before.value)
                            != _comparable_cell_value(after.value)
                        )
                    )
                    # Compare stored literals, not recalculation caches. A
                    # formula-only edit is not a literal-value observation.
                    value_changed = "value" in facets and (
                        before_formula != after_formula or (
                            not before_formula and (
                                before.data_type != after.data_type
                                or not _cell_values_equal(before.value, after.value)
                            )
                        )
                    )
                    style_changed = _cell_style_signature(
                        before,
                        source_style_signatures,
                    ) != _cell_style_signature(after, candidate_style_signatures)
                    style_changed = "style" in facets and style_changed
                    if not value_changed and not formula_changed and not style_changed:
                        continue
                    violations.append(
                        {
                            "code": "model_declared_preserve_range_changed",
                            "workbook": source.name,
                            "cell": f"{sheet_name}!{after.coordinate}",
                            "declared_range": str(item.get("range") or ""),
                            "source_text": str(
                                item.get("source_text")
                                or item.get("source_quote")
                                or ""
                            ),
                            "before": _bounded_cell_value(before.value),
                            "after": _bounded_cell_value(after.value),
                            "value_changed": value_changed,
                            "formula_changed": formula_changed,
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


def _cell_formula_error_markers(cell: Any) -> set[str]:
    """Distinguish Excel errors from labels and quoted formula string literals."""
    value = cell.value
    if not isinstance(value, str):
        return set()
    if cell.data_type == "e":
        return {value.upper()} & set(_FORMULA_ERROR_MARKERS)
    if cell.data_type != "f" or not any(marker in value.upper() for marker in _FORMULA_ERROR_MARKERS):
        return set()
    tokens = _formula_tokens(value)
    if not tokens:
        # A parser limitation is not proof that a literal string is an error.
        return set()
    return {token.value.upper() for token in tokens
            if token.type == "OPERAND" and token.subtype == "ERROR"} & set(_FORMULA_ERROR_MARKERS)


def _chart_axis_reference_report(path: Path) -> dict[str, Any]:
    """Check legacy OOXML cross-axis references, not chart aesthetics/types.

    Multiple chart groups may legally share axes. We only report a crossAx
    whose identifier has no axis declaration in that same plotArea. Unknown
    extensions and bounded scans are not promoted to proof of invalidity.
    """
    ns = {"c": "http://schemas.openxmlformats.org/drawingml/2006/chart"}
    axis_tags = {"catAx", "valAx", "dateAx", "serAx"}
    issues: list[dict[str, Any]] = []
    try:
        with ZipFile(path) as package:
            parts = [p for p in package.infolist() if re.fullmatch(r"xl/charts/chart\d+\.xml", p.filename)]
            if len(parts) > 128 or sum(p.file_size for p in parts) > 4_000_000:
                return {"status": "truncated", "issues": []}
            for part in parts:
                root = ElementTree.fromstring(package.read(part))
                # AlternateContent can supply alternate declarations. Do not
                # infer unresolved references without interpreting that branch.
                if any(e.tag.rsplit("}", 1)[-1] == "AlternateContent" for e in root.iter()):
                    return {"status": "unsupported", "issues": []}
                for area in root.findall(".//c:plotArea", ns):
                    axes = [e for e in area if e.tag in {f"{{{ns['c']}}}{t}" for t in axis_tags}]
                    ids = {e.find("c:axId", ns).get("val") for e in axes if e.find("c:axId", ns) is not None}
                    if None in ids:
                        return {"status": "unsupported", "issues": []}
                    for axis in axes:
                        own, cross = axis.find("c:axId", ns), axis.find("c:crossAx", ns)
                        if cross is not None and cross.get("val") is None:
                            return {"status": "unsupported", "issues": []}
                        if own is not None and cross is not None and cross.get("val") not in ids:
                            issues.append({"code": "chart_axis_reference_missing", "part": part.filename,
                                           "axis_id": own.get("val"), "missing_axis_id": cross.get("val"),
                                           "declared_axis_ids": sorted(ids)})
                            if len(issues) > 128:
                                return {"status": "truncated", "issues": []}
        return {"status": "complete", "issues": issues}
    except (OSError, ValueError, BadZipFile, ElementTree.ParseError) as exc:
        return {"status": "unavailable", "issues": [], "error": type(exc).__name__}


@_timed_candidate_check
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
        # Internal ticket for later evidence-only recovery; never in model receipts.
        with path.open("rb") as stream:
            report["artifact_sha256"] = hashlib.file_digest(stream, "sha256").hexdigest()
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
            validate_workbook_package(path)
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
                            if _cell_formula_error_markers(cell):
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


@_timed_candidate_check
def _attach_workbook_diffs(
    observations: list[dict[str, Any]],
    *,
    output_files: list[Path],
    workspace_root: Path,
    write_scope_ranges: list[dict[str, Any]] | None = None,
    workbook_evidence_store: WorkbookEvidenceStore | None = None,
) -> None:
    evidence_store = workbook_evidence_store or WorkbookEvidenceStore()
    source_workbooks = sorted(
        path
        for path in workspace_root.iterdir()
        if path.is_file() and path.suffix.casefold() in {".xlsx", ".xlsm", ".xltx", ".xltm"}
    )
    for observation, output_file in zip(observations, output_files):
        if observation.get("kind") != "workbook" or not observation.get("readable"):
            continue
        source = _select_source_workbook(source_workbooks, output_file, (observation.get('workbook_operations') or {}).get('source'))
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
        workbook_diff = evidence_store.cached_check("bounded_diff", [source, output_file],
            {"write_scope_ranges": write_scope_ranges},
            lambda: _bounded_workbook_diff(source, output_file, write_scope_ranges=write_scope_ranges))
        source_axes = evidence_store.cached_check("chart_axis_references_v1", [source], {},
                                                 lambda: _chart_axis_reference_report(source))
        candidate_axes = evidence_store.cached_check("chart_axis_references_v1", [output_file], {},
                                                    lambda: _chart_axis_reference_report(output_file))
        observation["chart_axis_reference_check"] = {"source_status": source_axes["status"],
                                                     "candidate_status": candidate_axes["status"]}
        observation["new_chart_axis_reference_issues"] = []
        if source_axes["status"] == candidate_axes["status"] == "complete":
            # Part ordinals can change on save; do not flag an existing defect
            # merely because a chart was renumbered.
            def axis_key(issue):
                return (issue["axis_id"], issue["missing_axis_id"], tuple(issue["declared_axis_ids"]))
            existing = {axis_key(issue) for issue in source_axes["issues"]}
            observation["new_chart_axis_reference_issues"] = [issue for issue in candidate_axes["issues"]
                                                             if axis_key(issue) not in existing]
        topology_delta = _timed_candidate_call('formula_topology',
            lambda: evidence_store.compare_formula_topology(source, output_file))
        workbook_diff["formula_topology_delta"] = topology_delta
        if topology_delta.get("hard_blocking_new_cycles"):
            issues = workbook_diff.setdefault("proven_formula_issues", [])
            seen = {
                (str(item.get("code") or ""), str(item.get("cell") or ""))
                for item in issues
                if isinstance(item, dict)
            }
            for cycle_index, component in enumerate(
                topology_delta.get("new_cycle_components") or [],
                start=1,
            ):
                cycle_cells = [str(cell) for cell in component]
                for cell in cycle_cells:
                    key = ("new_static_formula_cycle", cell)
                    if key in seen or len(issues) >= 40:
                        continue
                    seen.add(key)
                    issues.append(
                        {
                            "code": "new_static_formula_cycle",
                            "cell": cell,
                            "cycle_index": cycle_index,
                            "cycle_cells": cycle_cells[:20],
                            "authority": (
                                "exact_new_static_formula_cycle_outside_"
                                "preserved_iterative_model_regime"
                            ),
                        }
                    )
        observation["workbook_diff"] = workbook_diff
        _attach_formula_error_comparison(
            observation,
            source=source,
            candidate=output_file,
        )
        # Keep ordinary Python candidates on the same saved-artifact state
        # contract as native Excel operations.  The shallow directory is cheap
        # and factual; object details remain an explicit, paginated query.
        operations = observation.setdefault("workbook_operations", {})
        if not isinstance(operations, dict):
            operations = {}
            observation["workbook_operations"] = operations
        try:
            operations.setdefault(
                "state",
                evidence_store.inspect_objects(
                    output_file,
                    kind="directory",
                    limit=20,
                    version_bound_to="saved_candidate",
                    include_state=True,
                    property_limit=3,
                ),
            )
        except Exception as exc:
            operations.setdefault(
                "state",
                {
                    "schema_version": "dataflow.processing.workbook_state.v1",
                    "status": "unavailable",
                    "source": "saved_ooxml",
                    "version_bound_to": "saved_candidate",
                    "kind": "directory",
                    "objects": [],
                    "total_count": 0,
                    "truncated": False,
                    "supported_kinds": [],
                    "supported_fields": [],
                    "message": f"state read unavailable: {type(exc).__name__}",
                },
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
            edits = (observation.get("executed_structure_plan") or {}).get(source.name, [])
            ancestor = relocate_cell_id(cell_id, edits, reverse=True)
            source_coordinate = ancestor.rsplit("!", 1)[1] if ancestor else None
            source_markers = (_cell_formula_error_markers(source_workbook[sheet_name][source_coordinate])
                              if source_coordinate else set())
            candidate_markers = _cell_formula_error_markers(candidate_workbook[sheet_name][coordinate])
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


def _apply_excel_recalculation_report(
    observation: dict[str, Any],
    report: dict[str, Any],
    *,
    source_name: str,
    authority: str,
) -> None:
    """Project a host-owned same-session calculation report onto an observation."""

    candidate_errors = {
        str(cell) for cell in report.get("formula_error_cells") or [] if str(cell)
    }
    source_errors = {
        str(cell) for cell in report.get("source_formula_error_cells") or [] if str(cell)
    }
    edits = (observation.get("executed_structure_plan") or {}).get(source_name, [])
    relocated_source_errors = {
        mapped
        for cell in source_errors
        if (mapped := relocate_cell_id(cell, edits)) is not None
    }
    preexisting = sorted(candidate_errors & relocated_source_errors, key=str.casefold)
    introduced = sorted(candidate_errors - relocated_source_errors, key=str.casefold)
    projected = {
        key: value
        for key, value in report.items()
        if key not in {"formula_error_cells", "source_formula_error_cells"}
    }
    projected["status"] = "available"
    projected["authority"] = authority
    if source_name:
        projected["source"] = source_name
    projected["new_formula_error_cells"] = introduced[:80]
    projected["preexisting_formula_error_cells"] = preexisting[:80]
    observation["excel_recalculation"] = projected
    observation["formula_error_cells"] = sorted(
        {
            *[str(cell) for cell in observation.get("formula_error_cells") or []],
            *candidate_errors,
        },
        key=str.casefold,
    )[:200]
    observation["new_formula_error_cells"] = sorted(
        {
            *[str(cell) for cell in observation.get("new_formula_error_cells") or []],
            *introduced,
        },
        key=str.casefold,
    )[:200]
    observation["preexisting_formula_error_cells"] = sorted(
        {
            *[str(cell) for cell in observation.get("preexisting_formula_error_cells") or []],
            *preexisting,
        },
        key=str.casefold,
    )[:200]
    comparison = dict(observation.get("formula_error_comparison") or {})
    comparison.update(
        {
            "applicable": True,
            "engine": "microsoft_excel",
            "source": source_name,
            "observed_error_count": len(candidate_errors),
            "preexisting_error_count": len(preexisting),
            "new_error_count": len(introduced),
        }
    )
    observation["formula_error_comparison"] = comparison


def _select_source_workbook(sources: list[Path], output: Path, source_name: str | None = None) -> Path | None:
    if source_name is not None:
        matches = [source for source in sources if source.name == source_name]
        return matches[0] if len(matches) == 1 else None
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


def _formula_tokens(formula: str) -> list[Any]:
    try:
        return [item for item in Tokenizer(formula).items if item.type != "WSPACE"]
    except Exception:
        return []


def _canonical_formula_reference(
    workbook: Any,
    *,
    default_sheet: str,
    token: Any,
) -> str | None:
    if getattr(token, "type", "") != "OPERAND" or getattr(token, "subtype", "") != "RANGE":
        return None
    resolved = _resolve_simple_reference(
        workbook,
        default_sheet=default_sheet,
        reference=str(getattr(token, "value", "") or ""),
    )
    if resolved is None:
        return None
    sheet_name, cell = resolved
    return f"{sheet_name}!{cell.coordinate}"


def _same_sign_duplicate_references(
    workbook: Any,
    *,
    worksheet: Any,
    formula: str,
) -> list[dict[str, Any]]:
    """Find only exact repeated operands in a flat additive expression.

    Repetition can be intentional weighting, so even this high-precision shape
    is evidence for inspection rather than proof of an error.
    """

    items = _formula_tokens(formula)
    if not items or len(items) % 2 == 0:
        return []
    signed_references: list[tuple[str, str]] = []
    for index, item in enumerate(items):
        if index % 2 == 0:
            reference = _canonical_formula_reference(
                workbook,
                default_sheet=worksheet.title,
                token=item,
            )
            if reference is None:
                return []
            sign = "+" if index == 0 else str(items[index - 1].value)
            signed_references.append((sign, reference))
            continue
        if item.type != "OPERATOR-INFIX" or item.value not in {"+", "-"}:
            return []
    counts: dict[tuple[str, str], int] = {}
    for signed_reference in signed_references:
        counts[signed_reference] = counts.get(signed_reference, 0) + 1
    return [
        {
            "reference": reference,
            "sign": sign,
            "occurrences": count,
        }
        for (sign, reference), count in sorted(counts.items())
        if count > 1
    ]


@_timed_candidate_check
def _formula_anomaly_advisories(
    source_workbook: Any,
    candidate_workbook: Any,
    *,
    max_formula_cells: int = 50_000,
    max_advisories: int = 12,
) -> dict[str, Any]:
    """Return a bounded, workbook-wide advisory formula evidence scan.

    The scan deliberately reports a narrow syntactic fact (the same cell
    reference occurs more than once with the same sign in a flat additive
    expression) and dependency impact. It never asserts the formula is wrong.
    """

    formulas: dict[str, tuple[Any, Any, str]] = {}
    reverse_dependencies: dict[str, set[str]] = {}
    scan_truncated = False
    for worksheet in candidate_workbook.worksheets:
        # Resolving a reference can materialize a previously absent cell in
        # openpyxl. Iterate over a snapshot so observation never mutates the
        # dictionary being traversed.
        for cell in list(worksheet._cells.values()):
            formula = _formula_text(cell.value)
            if not formula.startswith("="):
                continue
            if len(formulas) >= max_formula_cells:
                scan_truncated = True
                break
            cell_id = f"{worksheet.title}!{cell.coordinate}"
            formulas[cell_id] = (worksheet, cell, formula)
            for token in _formula_tokens(formula):
                reference = _canonical_formula_reference(
                    candidate_workbook,
                    default_sheet=worksheet.title,
                    token=token,
                )
                if reference is not None:
                    reverse_dependencies.setdefault(reference, set()).add(cell_id)
        if scan_truncated:
            break

    def downstream_counts(cell_id: str) -> tuple[int, int]:
        direct = set(reverse_dependencies.get(cell_id, set()))
        reached = set(direct)
        frontier = list(direct)
        while frontier and len(reached) < 10_000:
            current = frontier.pop()
            for dependent in reverse_dependencies.get(current, set()):
                if dependent in reached:
                    continue
                reached.add(dependent)
                frontier.append(dependent)
        return len(direct), len(reached)

    advisories: list[dict[str, Any]] = []
    source_sheet_lookup = {
        str(name).casefold(): str(name) for name in source_workbook.sheetnames
    }
    for cell_id, (worksheet, cell, formula) in formulas.items():
        repeated = _same_sign_duplicate_references(
            candidate_workbook,
            worksheet=worksheet,
            formula=formula,
        )
        if not repeated:
            continue
        source_sheet_name = source_sheet_lookup.get(worksheet.title.casefold())
        source_formula = ""
        if source_sheet_name is not None:
            source_formula = _formula_text(
                source_workbook[source_sheet_name][cell.coordinate].value
            )
        direct_count, transitive_count = downstream_counts(cell_id)
        for duplicate in repeated:
            advisories.append(
                {
                    "code": "same_reference_repeated_with_same_sign",
                    "cell": cell_id,
                    "formula": _bounded_text(formula, 220),
                    "repeated_reference": duplicate["reference"],
                    "sign": duplicate["sign"],
                    "occurrences": duplicate["occurrences"],
                    "direct_formula_dependents": direct_count,
                    "transitive_formula_dependents": transitive_count,
                    "origin": (
                        "preexisting_same_formula"
                        if source_formula.casefold() == formula.casefold()
                        else "candidate_introduced_or_changed"
                    ),
                    "authority": "advisory_only",
                    "message": (
                        "Repeated operands can be intentional weighting. Inspect neighboring "
                        "periods and business labels before changing this formula."
                    ),
                }
            )
    advisories.sort(
        key=lambda item: (
            -int(item.get("transitive_formula_dependents") or 0),
            -int(item.get("direct_formula_dependents") or 0),
            -int(item.get("occurrences") or 0),
            str(item.get("cell") or "").casefold(),
        )
    )
    return {
        "applicable": True,
        "formula_cells_scanned": len(formulas),
        "scan_truncated": scan_truncated,
        "advisory_count_before_limit": len(advisories),
        "advisories": advisories[:max_advisories],
        "policy": (
            "narrow syntactic and dependency evidence only; never blocks execution, "
            "authorizes a write, or proves business semantics"
        ),
    }


def _shared_data_table_outputs(source_sheet: Any, candidate_sheet: Any) -> list[tuple]:
    """Identify native calculation outputs only where both definitions match.

    A changed cache inside these ranges is observable, but not proof of a
    direct script write. A deleted/changed Data Table is NOT exempted. Compare
    native attributes including both input bindings, not just the range.
    """
    ranges = []
    for cell in source_sheet._cells.values():
        value = cell.value
        if not isinstance(value, DataTableFormula):
            continue
        other = candidate_sheet.cell(cell.row, cell.column).value
        if not isinstance(other, DataTableFormula) or dict(value) != dict(other):
            continue
        try:
            ranges.append((*range_boundaries(value.ref), cell.coordinate))
        except (TypeError, ValueError):
            continue
    return ranges


def _cell_change_kind(before: Any, after: Any, value_changed: bool,
                      data_table_outputs: list[tuple]) -> str:
    if not value_changed:
        return "style_only"
    if (isinstance(before.value, DataTableFormula) or isinstance(after.value, DataTableFormula)
            or _formula_text(before.value).startswith("=")
            or _formula_text(after.value).startswith("=")):
        return "formula"
    if any(c0 <= after.column <= c1 and r0 <= after.row <= r1
           and after.coordinate != anchor for c0, r0, c1, r1, anchor in data_table_outputs):
        return "calculation_output"
    return "value"


def _formula_change_context(source_book: Any, candidate_book: Any, sheet: str, coordinate: str) -> dict[str, Any]:
    """Same-coordinate facts, not lineage or a claim that a formula is correct.

    Use books already open for the diff. Only direct static references are
    sampled; names, external/dynamic references retain explicit limitations.
    """
    before = source_book[sheet][coordinate].value
    after = candidate_book[sheet][coordinate].value
    refs: list[str] = []
    unresolved: list[str] = []
    for value in (before, after):
        if isinstance(value, str) and value.startswith("="):
            found, missing = _formula_references(value, sheet)
            refs.extend(found)
            unresolved.extend(missing)
    refs = list(dict.fromkeys(refs))
    cells = []
    for reference in refs[:8]:
        parsed = _split_reference(reference, sheet)
        if parsed is None:
            unresolved.append(reference)
            continue
        source_sheet, cell = parsed
        fact: dict[str, Any] = {"cell": reference}
        for version, book in (("input", source_book), ("candidate", candidate_book)):
            if source_sheet not in book.sheetnames:
                fact[version] = {"status": "missing_sheet"}
            else:
                value = book[source_sheet][cell].value
                text = _bounded_cell_value(value)
                fact[version] = {"status": "present", "blank": value is None,
                                 "value_or_formula": text,
                                 "text_truncated": len(str(value or "")) > len(text)}
        cells.append(fact)
    return {"input_formula_or_value": before if isinstance(before, (str, int, float, bool, type(None))) else _bounded_cell_value(before),
            "candidate_formula_or_value": after if isinstance(after, (str, int, float, bool, type(None))) else _bounded_cell_value(after),
            "comparison_basis": "same_coordinates_in_input_and_candidate; not relocated lineage or calculated values",
            "direct_sources": cells, "direct_sources_truncated": len(refs) > len(cells),
            "unresolved_references": list(dict.fromkeys(unresolved)),
            "dependency_scope": "static_direct_references_only; dynamic targets not evaluated"}


@_timed_candidate_check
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
        "change_kind_counts": {"formula": 0, "value": 0, "calculation_output": 0, "style_only": 0},
        "changed_cells": [],
        "changed_sheet_summary": [],
        "proven_formula_issues": [],
        "formula_pattern_warnings": [],
        "formula_anomaly_scan": {
            "applicable": False,
            "reason": "no_formula_change_observed",
            "advisories": [],
            "policy": "advisory_only",
        },
        "preservation_risks": [],
        "changed_cells_policy": (
            "bounded samples of observed input/output differences; sample truncation does not mean "
            "the candidate execution or workbook is incomplete; differences do not identify their writer; "
            "formula/content differences precede calculation outputs and style-only samples"
        ),
    }
    scope_ranges = [
        item for item in (write_scope_ranges or []) if isinstance(item, dict)
    ]
    range_hit_counts = [
        {
            "workbook": str(item.get("workbook") or ""),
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
                "workbook": str(item.get("workbook") or ""),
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
        change_topology: dict[tuple[str, str, bool], dict[int, set[int]]] = {}
        source_style_signatures: dict[int, tuple[Any, ...]] = {}
        candidate_style_signatures: dict[int, tuple[Any, ...]] = {}
        # IDs are workbook-local, so compare each source/candidate pair using
        # the existing complete signatures once. Never equate IDs across files.
        style_pair_changes: dict[tuple[int, int], bool] = {}
        samples_by_kind: dict[str, list] = {key: [] for key in report["change_kind_counts"]}
        for sheet_name in source_names:
            if sheet_name not in candidate_book.sheetnames:
                continue
            source_sheet = source_book[sheet_name]
            candidate_sheet = candidate_book[sheet_name]
            data_table_outputs = _shared_data_table_outputs(source_sheet, candidate_sheet)
            coordinates = set(source_sheet._cells) | set(candidate_sheet._cells)
            loaded_cells += len(coordinates)
            if loaded_cells > max_loaded_cells:
                report["scan_truncated"] = True
                report["reason"] = "materialized_cell_count_exceeds_probe_diff_budget"
                break
            for row, column in sorted(coordinates):
                before = source_sheet.cell(row=row, column=column)
                after = candidate_sheet.cell(row=row, column=column)
                value_changed = not _cell_values_equal(before.value, after.value)
                style_pair = (int(before.style_id), int(after.style_id))
                if style_pair not in style_pair_changes:
                    style_pair_changes[style_pair] = _cell_style_signature(
                        before, source_style_signatures,
                    ) != _cell_style_signature(after, candidate_style_signatures)
                style_changed = style_pair_changes[style_pair]
                if not value_changed and not style_changed:
                    continue
                change_kind = _cell_change_kind(before, after, value_changed, data_table_outputs)
                report["change_kind_counts"][change_kind] += 1
                topology_kind = change_kind if value_changed else "style_only"
                topology_key = (sheet_name, topology_kind, bool(style_changed))
                change_topology.setdefault(topology_key, {}).setdefault(int(row), set()).add(int(column))
                if scope_ranges:
                    cell_name = f"{sheet_name}!{after.coordinate}"
                    matching_scope_indexes = [
                        index
                        for index, scope in enumerate(scope_ranges)
                        if _declared_target_contains_cell(
                            scope,
                            cell_name,
                            workbook=source.name,
                        )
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
                                    "workbook": source.name,
                                    "cell": cell_name,
                                    "before": _bounded_cell_value(before.value),
                                    "after": _bounded_cell_value(after.value),
                                    "value_changed": value_changed,
                                    "style_changed": style_changed,
                                    "change_kind": change_kind,
                                    "change_origin": "not_attributed",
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
                if value_changed and change_kind == "formula":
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
                if len(samples_by_kind[change_kind]) < max_changed_samples:
                    samples_by_kind[change_kind].append(
                        {
                            "workbook": source.name,
                            "cell": f"{sheet_name}!{after.coordinate}",
                            "before": _bounded_cell_value(before.value),
                            "after": _bounded_cell_value(after.value),
                            "before_blank": _cell_value_is_blank(before.value),
                            "after_blank": _cell_value_is_blank(after.value),
                            "value_changed": value_changed,
                            "style_changed": style_changed,
                            "change_kind": change_kind,
                            "change_origin": "not_attributed",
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
        report["changed_cells"] = [
            item for items in samples_by_kind.values() for item in items
        ][:max_changed_samples]
        ranges, range_count, ranges_truncated = _coalesced_change_topology(
            change_topology, max_ranges=2048,
        )
        report["changed_ranges"] = ranges
        report["changed_range_count"] = range_count
        report["changed_ranges_truncated"] = ranges_truncated
        report["changed_ranges_complete"] = bool(
            not report["scan_truncated"] and not ranges_truncated
        )
        for item in report["changed_cells"][:8]:
            if item.get("change_kind") == "formula":
                sheet, coordinate = item["cell"].rsplit("!", 1)
                item["formula_comparison"] = _formula_change_context(
                    source_book, candidate_book, sheet, coordinate,
                )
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
        if report["formula_change_count"]:
            report["formula_anomaly_scan"] = _formula_anomaly_advisories(
                source_book,
                candidate_book,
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


def _coalesced_change_topology(
    grouped: dict[tuple[str, str, bool], dict[int, set[int]]],
    *,
    max_ranges: int,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Coalesce every scanned changed coordinate without including empty gaps.

    A rectangle is formed only from identical contiguous horizontal spans on
    adjacent rows. Value/formula/calculation-output classes stay separate;
    style changes are an independent attribute of each class.
    """
    result: list[dict[str, Any]] = []
    total = 0
    for (sheet, change_kind, style_changed), rows in sorted(
        grouped.items(), key=lambda item: (item[0][0].casefold(), item[0][1], item[0][2])
    ):
        horizontal: list[tuple[int, int, int]] = []
        for row, columns in sorted(rows.items()):
            start = previous = None
            for column in sorted(columns):
                if start is None:
                    start = previous = column
                elif column == previous + 1:
                    previous = column
                else:
                    horizontal.append((row, start, previous))
                    start = previous = column
            if start is not None:
                horizontal.append((row, start, previous))

        active: dict[tuple[int, int], tuple[int, int]] = {}
        rectangles: list[tuple[int, int, int, int]] = []
        last_row: int | None = None
        for row, first_column, last_column in horizontal:
            if last_row is not None and row != last_row:
                for span, (first_row, final_row) in list(active.items()):
                    if final_row < row - 1:
                        rectangles.append((span[0], first_row, span[1], final_row))
                        active.pop(span)
            span = (first_column, last_column)
            previous = active.get(span)
            active[span] = (previous[0] if previous and previous[1] == row - 1 else row, row)
            last_row = row
        for span, (first_row, final_row) in active.items():
            rectangles.append((span[0], first_row, span[1], final_row))

        for first_column, first_row, last_column, final_row in sorted(
            rectangles, key=lambda item: (item[1], item[0], item[3], item[2])
        ):
            total += 1
            if len(result) >= max_ranges:
                continue
            start = f"{get_column_letter(first_column)}{first_row}"
            end = f"{get_column_letter(last_column)}{final_row}"
            result.append({
                "sheet": sheet,
                "range": start if start == end else f"{start}:{end}",
                "change_kind": change_kind,
                "style_changed": style_changed,
                "changed_cell_count": (last_column - first_column + 1) * (final_row - first_row + 1),
            })
    return result, total, total > len(result)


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
    if isinstance(value, DataTableFormula):
        # Ref alone misses edits of r1/r2 (the native input bindings).
        return (type(value).__name__, json.dumps(dict(value), sort_keys=True), str(value.ref))
    text = getattr(value, "text", None)
    reference = getattr(value, "ref", None)
    if text is not None or reference is not None:
        return (type(value).__name__, str(text or ""), str(reference or ""))
    return value


def _cell_values_equal(before: Any, after: Any) -> bool:
    """Ignore only sub-precision float noise introduced by workbook round trips."""

    if (
        isinstance(before, (int, float))
        and not isinstance(before, bool)
        and isinstance(after, (int, float))
        and not isinstance(after, bool)
    ):
        left = float(before)
        right = float(after)
        if math.isfinite(left) and math.isfinite(right):
            return math.isclose(left, right, rel_tol=1e-12, abs_tol=1e-12)
    return _comparable_cell_value(before) == _comparable_cell_value(after)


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
