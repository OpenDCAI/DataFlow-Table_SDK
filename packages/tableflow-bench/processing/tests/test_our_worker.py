from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from tableflow_bench.processing.our_worker import _selected_output


def test_workspace_policy_and_tariff_are_forwarded_without_defaults(tmp_path, monkeypatch):
    import json
    import pytest
    from tableflow_bench.processing.contracts import workspace_runtime_policy
    from tableflow_bench.processing.cli import _parser
    from tableflow_bench.processing.runner import estimate_records_cost
    from tableflow.processing.config import ProcessingClaudeSDKConfig
    args = _parser().parse_args(['run', '--backend', 'our', '--task', 'Template/01_01',
        '--allow-paid', '--budget-ledger', str(tmp_path/'credits.sqlite'), '--max-total-credits', '10',
        '--credit-rates', '2', '8', '.2', '2', '--our-protocol', 'openai_responses', '--precise-queries'])
    env = workspace_runtime_policy(allow_paid=args.allow_paid, ledger=args.budget_ledger,
        cap=args.max_total_credits, rates=args.credit_rates, precise_queries=args.precise_queries,
        protocol=args.our_protocol)
    for key, value in env.items(): monkeypatch.setenv(key, value)
    cfg = ProcessingClaudeSDKConfig()
    assert cfg.swe_allow_paid and cfg.swe_precise_queries
    assert cfg.swe_provider_protocol == 'openai_responses'
    assert cfg.swe_budget_ledger == tmp_path/'credits.sqlite'
    assert cfg.swe_max_total_credits == 10
    assert cfg.swe_credit_rates == (2,8,.2,2)
    rows = [{'usage': dict(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000)}]
    assert estimate_records_cost(rows, cfg.swe_credit_rates) == 12.2
    assert estimate_records_cost(rows) is None
    from tableflow_bench.processing.runner import run_backend
    with pytest.raises(ValueError, match='explicit credit_rates'):
        run_backend([], backend='codex', model='test', base_url='https://example.invalid',
                    api_key='test-only', run_root=tmp_path/'run', cost_cap=1)
    with pytest.raises(ValueError): workspace_runtime_policy(allow_paid=True, ledger=args.budget_ledger, cap=10, rates=None)
    with pytest.raises(ValueError): workspace_runtime_policy(allow_paid=False, ledger=args.budget_ledger, cap=10, rates=args.credit_rates)


def _workbook(path: Path, value: str) -> None:
    workbook = Workbook()
    workbook.active["A1"] = value
    workbook.save(path)
    workbook.close()


class OurWorkerTests(unittest.TestCase):
    def test_selected_artifact_wins_over_other_readable_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            selected = root / "selected.xlsx"
            stale = root / "stale.xlsx"
            _workbook(selected, "selected")
            _workbook(stale, "stale")

            payload = {
                "success": True,
                "selected_artifacts": [str(selected)],
                "selected_attempt": 1,
                "attempts": [
                    {
                        "attempt_index": 1,
                        "execution_result": {"output_files": [str(stale)]},
                    }
                ],
            }

            self.assertEqual(_selected_output(payload, "workbook"), selected)

    def test_unsubmitted_attempt_is_not_published(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            fallback = root / "fallback.xlsx"
            _workbook(fallback, "fallback")
            payload = {
                "selected_attempt": 2,
                "attempts": [
                    {
                        "attempt_index": 2,
                        "execution_result": {"output_files": [str(fallback)]},
                    }
                ],
            }

            self.assertIsNone(_selected_output(payload, "workbook"))

    def test_success_without_accepted_artifact_is_not_published(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fallback = Path(temporary) / "fallback.xlsx"
            _workbook(fallback, "fallback")
            payload = {"success": True, "selected_attempt": 1,
                       "attempts": [{"attempt_index": 1,
                                     "execution_result": {"output_files": [str(fallback)]}}]}
            self.assertIsNone(_selected_output(payload, "workbook"))


if __name__ == "__main__":
    unittest.main()
