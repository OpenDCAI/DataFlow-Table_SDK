"""Offline regression tests for EXACT_RELIABILITY_PLAN.md.

These tests exercise the execution-event and model-owned contract boundaries
without a provider call or a live Excel session.  They deliberately check
that advisory metadata is retained as provenance while never becoming a
business-correctness verdict or an implicit retry permission.
"""

from __future__ import annotations

from types import SimpleNamespace

from openpyxl import Workbook

from tableflow.processing.runtime.candidate_probe import (
    CandidateProbeSession,
    _contract_observations,
    _ground_declared_preserve_ranges_detailed,
    _ground_declared_write_targets,
    _ground_formula_error_targets,
    _declared_preserve_violations,
)
from tableflow.processing.runtime.execution_events import (
    dispatch_execution_event,
    make_execution_event,
)
from tableflow.processing.runtime.workbook_contract import WorkbookProtocolError
from tableflow.processing.runtime.workbook_service import _service_error_details
from tableflow.processing.tools.processing_tools import (
    _compact_contract_observations,
    _public_candidate_receipt,
    _ordered_candidate_receipt,
)


def _make_workbook(path, *sheets: str) -> None:
    workbook = Workbook()
    workbook.active.title = sheets[0]
    for sheet in sheets[1:]:
        workbook.create_sheet(sheet)
    workbook.save(path)
    workbook.close()


def test_typed_contract_binds_multiple_workbooks_and_sheets(tmp_path):
    _make_workbook(tmp_path / "input one.xlsx", "历史 Data", "Plan")
    _make_workbook(tmp_path / "input two.xlsx", "Plan")
    contract = {
        "write_targets": [
            {
                "workbook": "input one.xlsx",
                "sheet": "历史 Data",
                "range": "AA1:AB2",
                "change_mode": "replace",
                "source_quote": "replace the historical block",
            },
            {
                "workbook": "input two.xlsx",
                "sheet": "Plan",
                "range": "B3:C4",
                "change_mode": "fill_blank",
            },
        ],
        "preserve_targets": [
            {
                "workbook": "input one.xlsx",
                "sheet": "Plan",
                "range": "D8:D12",
                "facets": ["value", "formula"],
            }
        ],
        "formula_error_targets": [
            {
                "workbook": "input two.xlsx",
                "sheet": "Plan",
                "range": "F2:F3",
                "reason": "repair the existing formula errors",
            }
        ],
    }

    writes, complete, issues = _ground_declared_write_targets(tmp_path, contract)
    preserves, preserve_issues = _ground_declared_preserve_ranges_detailed(
        tmp_path, contract
    )
    formula_targets, formula_issues = _ground_formula_error_targets(
        tmp_path, contract
    )

    assert complete is True
    assert issues == []
    assert preserve_issues == []
    assert formula_issues == []
    assert {(item["workbook"], item["sheet"]) for item in writes} == {
        ("input one.xlsx", "历史 Data"),
        ("input two.xlsx", "Plan"),
    }
    assert preserves[0]["workbook"] == "input one.xlsx"
    assert formula_targets[0]["workbook"] == "input two.xlsx"


def test_omitted_workbook_is_not_guessed_when_inputs_are_ambiguous(tmp_path):
    _make_workbook(tmp_path / "a.xlsx", "Plan")
    _make_workbook(tmp_path / "b.xlsx", "Plan")
    grounded, complete, issues = _ground_declared_write_targets(
        tmp_path,
        {
            "write_targets": [
                {"sheet": "Plan", "range": "A1", "change_mode": "replace"}
            ]
        },
    )
    assert grounded == []
    assert complete is False
    assert "write_target_1_workbook_required_for_multiple_inputs" in issues


def test_contract_snapshot_retains_omissions_and_records_explicit_clear(tmp_path):
    _make_workbook(tmp_path / "input.xlsx", "Plan")
    session = CandidateProbeSession(
        workspace_root=tmp_path,
        probe_root=tmp_path / "probe",
        max_executions=0,
        excel_recalculation_mode="off",
        public_task="replace the forecast block",
    )
    declaration = {
        "write_targets": [
            {
                "workbook": "input.xlsx",
                "sheet": "Plan",
                "range": "D8:F12",
                "change_mode": "replace",
                "source_quote": "replace the forecast block",
            }
        ]
    }
    session.configure_task_contract(declaration)
    first = session._contract_snapshot()
    declaration["write_targets"][0]["range"] = "Z1"
    session.configure_task_contract({})
    retained = session._contract_snapshot()
    assert first["write_targets"][0]["range"] == "D8:F12"
    assert retained["write_targets"][0]["range"] == "D8:F12"

    session.configure_task_contract({"write_targets": []})
    cleared = session._contract_snapshot()
    assert cleared["write_targets"] == []
    assert cleared["revision"] > retained["revision"]

    session.executions = [
        {
            "candidate_id": "candidate_1",
            "contract_revision": first["revision"],
            "contract_snapshot": first,
            "contract_observations": {"status": "complete"},
        }
    ]
    report = session.report()
    assert report["candidates"][0]["contract_snapshot"] == first
    assert report["candidates"][0]["contract_observations"] == {"status": "complete"}


def test_contract_observation_keeps_ranges_quotes_and_delta_advisory():
    previous = {
        "revision": 1,
        "write_targets": [
            {"workbook": "input.xlsx", "sheet": "Plan", "range": "A1", "change_mode": "replace"}
        ],
    }
    current = {
        "revision": 2,
        "write_targets": [
            {
                "workbook": "input.xlsx",
                "sheet": "Plan",
                "range": "B1",
                "change_mode": "fill_blank",
                "source_quote": "fill the forecast",
            }
        ],
        "preserve_targets": [],
        "formula_error_targets": [],
        "write_contract_complete": True,
        "contract_warnings": [],
        "preserve_issues": [],
        "write_issues": [],
        "formula_error_issues": [],
        "hint_issues": [],
    }
    observations = _contract_observations(
        {
            "candidate_id": "candidate_2",
            "contract_snapshot": current,
            "declared_preserve_violations": [],
        },
        previous_snapshot=previous,
    )
    assert observations["declaration"]["write_targets"][0]["range"] == "B1"
    assert observations["source_quotes"][0]["quote"] == "fill the forecast"
    assert observations["declaration_delta"]["added_count"] == 1
    assert observations["declaration_delta"]["removed_count"] == 1
    compact = _compact_contract_observations(observations)
    assert compact == {}  # Changed intent alone is not a contradiction.


def test_contract_observation_compacts_production_preserve_fields_without_loss():
    observations = _contract_observations(
        {
            "candidate_id": "candidate_7",
            "contract_snapshot": {},
            "declared_preserve_violations": [
                {
                    "code": "model_declared_preserve_range_changed",
                    "workbook": "book.xlsx",
                    "cell": "Plan!A1",
                    "declared_range": "A1:A3",
                    "source_text": "keep the historical block",
                    "before": 1,
                    "after": 1,
                    "value_changed": False,
                    "formula_changed": False,
                    "style_changed": True,
                }
            ],
        }
    )
    compact = _compact_contract_observations(observations)
    sample = compact["preserve_changes"]["samples"][0]
    assert sample["workbook"] == "book.xlsx"
    assert sample["cell"] == "Plan!A1"
    assert sample["declared_range"] == "A1:A3"
    assert sample["changed_facets"] == ["style"]
    assert sample["reason"] == "model_declared_preserve_range_changed"
    assert "source_text" not in sample


def test_source_quote_provenance_is_private_but_actionable_warnings_remain_visible():
    source_only = _compact_contract_observations(
        {
            "warnings": ["write_targets_source_quote_not_found:1"],
            "preserve_changes": {"count": 0},
        }
    )
    assert source_only == {}

    mixed = _compact_contract_observations(
        {
            "warnings": [
                "write_targets_source_quote_not_found:1",
                "task_contract_write_targets_invalid_type",
            ],
            "preserve_changes": {"count": 0},
        }
    )
    assert mixed["warnings"] == ["task_contract_write_targets_invalid_type"]

    warnings = [f"write_targets_source_quote_not_found:{i}" for i in range(1, 10)]
    warnings.append("task_contract_unknown_field:important")
    filtered = _compact_contract_observations(
        {"warnings": warnings, "preserve_changes": {"count": 0}}
    )
    assert filtered["warnings"] == ["task_contract_unknown_field:important"]
    assert filtered["warnings_truncated"] is False


def test_malformed_contract_is_partial_not_reported_as_a_clear(tmp_path):
    _make_workbook(tmp_path / "input.xlsx", "Plan")
    session = CandidateProbeSession(
        workspace_root=tmp_path,
        probe_root=tmp_path / "probe",
        max_executions=0,
        excel_recalculation_mode="off",
        public_task="fill the forecast",
    )
    session.configure_task_contract({"write_targets": "not-an-array"})
    observations = _contract_observations(
        {
            "candidate_id": "candidate_bad_contract",
            "contract_snapshot": session._contract_snapshot(),
            "declared_preserve_violations": [],
        }
    )
    assert observations["status"] == "partial"
    assert "task_contract_write_targets_invalid_type" in observations["warnings"]


def test_nested_actionable_event_is_not_lost_when_outer_event_is_unknown():
    actionable = make_execution_event(
        stage="python",
        code="traceback",
        state="failed",
        origin="model_program",
        model_actionable=True,
        effects={"request": "partial", "session": "unknown", "script": "started_unknown"},
    )
    outer = make_execution_event(
        stage="lifecycle",
        code="close_failed",
        state="failed",
        origin="unknown",
        model_actionable=None,
        effects={"request": "partial", "session": "unknown", "script": "started_unknown"},
    )
    outer["related_events"] = [actionable]
    assert dispatch_execution_event(outer) == "feedback_to_model"


class _ComError(Exception):
    pass


def test_resource_hresult_is_not_proof_of_bad_formula():
    from tableflow.processing.runtime.workbook_operations import _native_exception_summary
    error = _ComError("resource failure")
    error.hresult = -2147352567
    error.excepinfo = (0, "Microsoft Excel", "Not enough memory", None, 0, -2147024882)
    assert _native_exception_summary(error)["resource_failure"] is True
    details, poisoned = _service_error_details(error, method="write", request_id="req-memory",
        api=SimpleNamespace(operation_phase="mutation", mutation_started=True, workbook_revision=1))
    assert poisoned is True
    assert details["model_actionable"] is None
    assert details["origin"] == "unknown"
    assert details["cause_evidence"]["classification_basis"] != "deterministic_native_mutation_rejection"


def test_native_hresult_and_excepinfo_survive_service_classification():
    error = _ComError("Excel rejected formula")
    error.hresult = -2146827284
    error.excepinfo = (0, "Microsoft Excel", "Unable to set Formula", None, 0, -2146827284)
    api = SimpleNamespace(
        operation_phase="mutation",
        mutation_started=True,
        workbook_revision=4,
    )
    details, poisoned = _service_error_details(
        error,
        method="write",
        request_id="req-1",
        api=api,
        parameter_names=["sheet", "address", "matrix"],
    )
    native = details["details"]["native_exception"]
    assert poisoned is True
    assert details["origin"] == "model_program"
    assert details["model_actionable"] is True
    assert native["hresult"]["hex"] == "0x800A03EC"
    assert native["excepinfo"]["description"] == "Unable to set Formula"

    wrapped = WorkbookProtocolError(
        "native_write_rejected",
        "Excel rejected formula",
        operation="write",
        phase="mutation",
        side_effects="unknown",
        details={"native_exception": native},
    )
    wrapped_details, _ = _service_error_details(
        wrapped,
        method="write",
        request_id="req-2",
        api=api,
    )
    assert wrapped_details["cause_evidence"]["native_exception"]["hresult"]["hex"] == "0x800A03EC"


def test_public_receipt_keeps_contract_observations_without_paths_or_scripts():
    receipt = _public_candidate_receipt(
        {
            "accepted": True,
            "candidate_id": "candidate_1",
            "evidence_status": "verified",
            "execution": {"ok": True, "returncode": 0, "stdout_tail": "", "stderr_tail": ""},
            "artifacts": [],
            "factual_blockers": [],
            "infrastructure_issues": [],
            "remaining_executions": 1,
            "contract_observations": {
                "schema_version": "dataflow.processing.contract_observations.v1",
                "status": "complete",
                "candidate_id": "candidate_1",
                "contract_revision": 1,
                "declaration": {
                    "write_targets": [{"workbook": "input.xlsx", "sheet": "Plan", "range": "A1"}],
                    "target_counts": {"write": 1, "preserve": 0, "formula_error": 0},
                },
                "source_quotes": [],
                "preserve_changes": {"count": 1, "samples": [{"cell": "Plan!A1", "before": 1, "after": 2}], "truncated": False},
                "declaration_delta": {"added_count": 1, "removed_count": 0, "replaced_count": 0},
                "warnings": [],
                "authority": "advisory",
            },
        }
    )
    contract = receipt["contract_observations"]
    assert contract["status"] == "preserve_conflict"
    assert contract["preserve_changes"]["count"] == 1
    assert contract["preserve_changes"]["samples"][0]["cell"] == "Plan!A1"
    assert "sha256" not in str(receipt)


def test_no_conflict_has_no_public_declaration():
    receipt = _public_candidate_receipt({
        "accepted": True, "candidate_id": "candidate_1",
        "execution": {"ok": True}, "artifacts": [],
        "contract_observations": {"status": "complete", "preserve_changes": {"count": 0}},
    })
    assert "contract_observations" not in receipt


def test_receipt_priority_preserves_requests_and_errors():
    raw = {"contract_observations": {"warnings": ["conflict"]},
           "observations": [{"cell": "A1"}], "execution": {"ok": True},
           "factual_blockers": [], "artifacts": [{"readable": True}]}
    keys = list(_ordered_candidate_receipt(raw))
    assert keys.index("observations") < keys.index("execution") < keys.index("contract_observations")
    raw["execution"]["ok"] = False
    keys = list(_ordered_candidate_receipt(raw))
    assert keys.index("execution") < keys.index("observations") < keys.index("contract_observations")


def test_preserve_facets_and_literal_types(tmp_path):
    from openpyxl.styles import Font
    before = Workbook()
    before.active.title = "Plan"
    before.active["A1"] = 1
    before.active["A2"] = "=1+1"
    before.save(tmp_path / "input.xlsx")
    before.active["A1"].font = Font(bold=True)
    before.active["A2"] = "=2+2"
    before.save(tmp_path / "output.xlsx")
    def changes(facets, address="A1:A2"):
        return _declared_preserve_violations(tmp_path / "input.xlsx", tmp_path / "output.xlsx", [
            {"sheet": "Plan", "range": address, "facets": facets}])
    assert changes(["value"]) == []
    assert [v["cell"] for v in changes(["formula"])] == ["Plan!A2"]
    assert [v["cell"] for v in changes(["style"])] == ["Plan!A1"]
    before.active["A1"] = True
    before.save(tmp_path / "output.xlsx")
    assert changes(["value"], "A1")[0]["value_changed"] is True
    before.close()


def test_conflicting_legacy_declaration_does_not_choose_nested(tmp_path):
    _make_workbook(tmp_path / "input.xlsx", "Plan")
    session = CandidateProbeSession(workspace_root=tmp_path, probe_root=tmp_path / "probe",
                                    max_executions=0, excel_recalculation_mode="off")
    def target(address):
        return {"workbook": "input.xlsx", "sheet": "Plan", "range": address, "change_mode": "replace"}
    session.configure_task_contract({"write_targets": [target("A1"), target("B1")]},
                                    legacy_write_targets=[target("A1"), target("C1")])
    snapshot = session._contract_snapshot()
    assert [t["range"] for t in snapshot["write_targets"]] == ["A1"]
    assert "legacy_and_nested_write_targets_conflict" in snapshot["contract_warnings"]
