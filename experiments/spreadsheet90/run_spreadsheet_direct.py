from __future__ import annotations

import subprocess
import sys
from pathlib import Path
from typing import Any


def recalculate_with_excel_com(
    workbook_path: str | Path,
    *,
    enabled: bool = True,
    timeout: int = 90,
) -> dict[str, Any]:
    """Best-effort Excel COM recalculation used by SpreadsheetBench runs.

    The full experiment runner is intentionally not bundled here. This local
    helper keeps the public runtime importable and performs recalculation only
    when the shared tools script is available next to the standalone folder.
    """

    workbook = Path(workbook_path)
    if not enabled:
        return {"status": "skipped", "reason": "disabled", "workbook": str(workbook)}
    if not workbook.is_file():
        return {"status": "error", "error": f"workbook not found: {workbook}"}

    candidates = [
        Path(__file__).resolve().parents[2] / "tools" / "excel_com_recalc.py",
        Path(__file__).resolve().parents[3] / "tools" / "excel_com_recalc.py",
    ]
    script = next((path for path in candidates if path.is_file()), None)
    if script is None:
        return {
            "status": "skipped",
            "reason": "excel_com_recalc.py not bundled",
            "workbook": str(workbook),
        }

    try:
        proc = subprocess.run(
            [sys.executable, str(script), str(workbook)],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except Exception as exc:
        return {"status": "error", "error": repr(exc), "workbook": str(workbook)}

    return {
        "status": "success" if proc.returncode == 0 else "error",
        "returncode": proc.returncode,
        "stdout": proc.stdout[-2000:],
        "stderr": proc.stderr[-2000:],
        "workbook": str(workbook),
    }
