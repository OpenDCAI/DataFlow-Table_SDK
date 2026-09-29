"""Requested evidence survives summary fitting and transport paging."""
import json

from openpyxl import Workbook

from tableflow.processing.runtime.candidate_probe import _bounded_workbook_diff
from tableflow.processing.tools.processing_tools import _fit_candidate_receipt, _public_change
from tableflow.processing.tools.observation_transport import ObservationTransport


def test_large_requests_are_preserved_and_paged_before_summaries():
    cells = [{"cell": f"A{i}", "value": "x" * 1000} for i in range(80)]
    receipt = {"candidate_id": "candidate_1", "execution": {"ok": True},
               "factual_blockers": ["formula warning"],
               "observations": [{"kind": "cells", "status": "complete", "cells": cells}],
               "summary": "y" * 10000}
    packed = _fit_candidate_receipt(receipt)
    assert packed["observations"][0]["cells"] == cells
    assert list(packed).index("observations") < list(packed).index("factual_blockers")
    transport = ObservationTransport()
    page = json.loads(transport.encode_reply(packed))
    records = list(page["records"])
    assert any(r["pointer"].startswith("/observations") for r in records)
    assert not any(r["pointer"] == "/summary" for r in records)
    while not page["delivery_complete"]:
        page = transport.read(**page["continuation"]["arguments"])
        records.extend(page["records"])
    recovered = [r["value"] for r in records if r["pointer"].startswith("/observations/0/cells/")]
    assert recovered == cells


def test_failure_reason_is_not_lost_to_summary_fitting():
    receipt = {"candidate_id": "candidate_1", "execution": {"ok": False, "stderr_tail": "SyntaxError: invalid syntax" + "\ncontext" * 100},
               "factual_blockers": ["candidate_execution_failed"], "observations": [], "noise": "x" * 20000}
    original = json.dumps(receipt)
    packed = _fit_candidate_receipt(receipt, max_bytes=500)
    assert packed["execution"] == receipt["execution"]
    assert list(packed).index("execution") < list(packed).index("observations")
    assert json.dumps(receipt) == original


def test_unreadable_artifact_precedes_requested_facts():
    packed = _fit_candidate_receipt({"execution": {"ok": True}, "observations": [],
                                    "artifacts": [{"readable": False}], "factual_blockers": ["unreadable"]})
    assert list(packed).index("factual_blockers") < list(packed).index("observations")


def test_summary_cannot_displace_bounded_before_after_diff():
    changes = [{'cell': f'S!A{i}', 'before': f'=B{i}', 'after': f'=-B{i}'} for i in range(1, 21)]
    diff = {'changed_cells': changes, 'changed_cells_truncated': False, 'changed_cell_count': 20}
    receipt = {'candidate_id': 'candidate_2', 'accepted': True, 'execution': {'ok': True},
               'observations': [{'status': 'complete', 'value': 0}],
               'factual_blockers': ['warning'], 'artifacts': [{'name': 'out.xlsx', 'workbook_diff': diff}],
               'watched_workbook_evidence': {'noise': 'x'*20000}}
    packed = _fit_candidate_receipt(receipt, max_bytes=500)
    assert packed['artifacts'][0]['workbook_diff'] == diff
    keys = list(packed)
    assert keys.index('observations') < keys.index('factual_blockers') < keys.index('artifacts')
    assert keys.index('artifacts') < keys.index('watched_workbook_evidence')
    assert receipt['artifacts'][0]['workbook_diff'] == diff


def test_formula_diff_has_input_candidate_and_direct_sources(tmp_path):
    book = Workbook()
    book.active.title = "Plan"
    book.create_sheet("Drivers")
    book["Drivers"]["A1"] = 0
    book["Plan"]["C1"] = "=Drivers!A1+Drivers!B1"
    source, candidate = tmp_path / "input.xlsx", tmp_path / "output.xlsx"
    book.save(source)
    book["Plan"]["C1"] = "=Drivers!A1*2+Missing!A1"
    book.save(candidate)
    diff = _bounded_workbook_diff(source, candidate)
    item = next(c for c in diff["changed_cells"] if c["cell"] == "Plan!C1")
    context = _public_change(item)["formula_comparison"]
    assert context["input_formula_or_value"] == "=Drivers!A1+Drivers!B1"
    assert context["candidate_formula_or_value"] == "=Drivers!A1*2+Missing!A1"
    facts = {row["cell"]: row for row in context["direct_sources"]}
    assert facts["'Drivers'!A1"]["input"]["blank"] is False
    assert facts["'Drivers'!B1"]["candidate"]["blank"] is True
    assert facts["'Missing'!A1"]["candidate"]["status"] == "missing_sheet"
    assert context["direct_sources_truncated"] is False
