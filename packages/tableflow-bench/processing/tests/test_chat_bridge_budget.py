from __future__ import annotations

import json
import tempfile
import threading
import unittest
from pathlib import Path

from tableflow_bench.processing.claude_chat_bridge import (
    _cost_usd,
    _record_budget_usage,
    _reserve_budget,
    _transaction_commit_ledger,
)


class ChatBridgeBudgetTests(unittest.TestCase):
    def test_cost_uses_configured_input_and_output_rates(self) -> None:
        self.assertEqual(
            _cost_usd(
                1_000_000,
                1_000_000,
                input_cost_per_million=2.0,
                output_cost_per_million=10.0,
            ),
            12.0,
        )

    def test_cost_separates_cache_read_and_write_rates(self) -> None:
        self.assertAlmostEqual(
            _cost_usd(
                1_000_000,
                1_000_000,
                input_cost_per_million=0.8,
                output_cost_per_million=4.0,
                cache_read_tokens=1_000_000,
                cache_write_tokens=1_000_000,
                cache_read_cost_per_million=0.08,
                cache_write_cost_per_million=1.0,
            ),
            5.88,
        )

    def test_conservative_reservation_blocks_before_upstream_call(self) -> None:
        state = {
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
            "reservations": {},
            "budget_exhausted": False,
        }
        lock = threading.Lock()
        rejected = _reserve_budget(
            state=state,
            request_index=1,
            request_body={"messages": [{"role": "user", "content": "x" * 1000}]},
            request_chars=1000,
            max_output_tokens=1000,
            max_cost_usd=0.001,
            input_cost_per_million=2.0,
            output_cost_per_million=10.0,
            lock=lock,
        )
        self.assertIsNone(rejected)
        self.assertTrue(state["budget_exhausted"])
        self.assertFalse(state["reservations"])

    def test_actual_usage_releases_reservation_and_accumulates_cost(self) -> None:
        state = {
            "input_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": 0.0,
            "reservations": {},
            "budget_exhausted": False,
        }
        lock = threading.Lock()
        reserved = _reserve_budget(
            state=state,
            request_index=1,
            request_body={"messages": [{"role": "user", "content": "hello"}]},
            request_chars=100,
            max_output_tokens=100,
            max_cost_usd=1.0,
            input_cost_per_million=2.0,
            output_cost_per_million=10.0,
            lock=lock,
        )
        self.assertIsNotNone(reserved)
        result = _record_budget_usage(
            state,
            request_index=1,
            input_tokens=1000,
            output_tokens=200,
            input_cost_per_million=2.0,
            output_cost_per_million=10.0,
            max_cost_usd=1.0,
            lock=lock,
        )
        self.assertFalse(state["reservations"])
        self.assertEqual(state["input_tokens"], 1000)
        self.assertEqual(state["output_tokens"], 200)
        self.assertAlmostEqual(result["estimated_cost_usd"], 0.004)

    def test_terminal_ledger_exposes_candidate_facts_without_private_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            runtime = root / "runtime"
            journal = runtime / ".p" / "abc" / "transaction.json"
            journal.parent.mkdir(parents=True)
            journal.write_text(
                json.dumps(
                    {
                        "submitted_candidate_id": "",
                        "executions": [
                            {
                                "candidate_id": "candidate_1",
                                "probe_dir": "private/path",
                                "script_sha256": "private-digest",
                            }
                        ],
                        "candidate_evidence_records": [
                            {
                                "candidate_id": "candidate_1",
                                "evidence_kind": "candidate_execution_receipt",
                                "details": {
                                    "submission_eligible": True,
                                    "deterministic_blockers": [],
                                    "advisory_findings": [],
                                    "artifacts": [
                                        {
                                            "name": "output.xlsx",
                                            "kind": "workbook",
                                            "readable": True,
                                            "changed_cell_count": 3,
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            pointer = root / "private_runtime.json"
            pointer.write_text(
                json.dumps({"private_runtime_root": str(runtime)}),
                encoding="utf-8",
            )
            ledger = _transaction_commit_ledger(pointer)
        self.assertEqual(ledger["candidates"][0]["candidate_id"], "candidate_1")
        serialized = json.dumps(ledger)
        self.assertNotIn("private/path", serialized)
        self.assertNotIn("private-digest", serialized)


if __name__ == "__main__":
    unittest.main()
