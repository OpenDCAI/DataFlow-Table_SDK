from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from openpyxl import Workbook

from tableflow_bench.processing.our_worker import _selected_output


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
                "selected_artifacts": [str(selected)],
                "selected_attempt": 1,
                "attempts": [
                    {
                        "attempt_index": 1,
                        "execution_result": {"output_files": [str(stale)]},
                    }
                ],
            }

            self.assertEqual(_selected_output(payload), selected)

    def test_attempt_scan_remains_a_legacy_fallback(self) -> None:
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

            self.assertEqual(_selected_output(payload), fallback)


if __name__ == "__main__":
    unittest.main()
