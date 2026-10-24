"""Delivery verification — the system's own quality gate on final outputs.

The router produces a final deliverable (a table file the caller named, or
the newest registered artifact). This module is the system-side verification
entry: it re-uses the boundary checks from the artifact registry plus a
shape-vs-contract comparison, and returns a structured report the CALLER can
act on (repair, resubmit, or accept).

Design notes:
- No LLM calls here: contract extraction stays with the caller (it needs a
  model and an API endpoint; this module stays pure and testable).
- The report is data, not prose: callers include orchestrators, harnesses,
  and product APIs, and each wants to decide policy itself.
- Checks are deliberately LOOSER than any downstream grader: they must never
  reject a correct deliverable (measured calibration: column-count checks
  hard-fire only at |diff| >= 2; ±1 questions are reported as soft notes).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .artifacts import Artifact, read_table_schema, verify_table_artifact


def delivery_report(
    path: str | Path,
    *,
    contract: dict[str, Any] | None = None,
    source_row_count: int | None = None,
) -> dict[str, Any]:
    """Verify a deliverable table against a question-derived contract.

    Parameters
    ----------
    path:
        The delivered file (csv/tsv).
    contract:
        Optional structured expectation, e.g. {"asked_columns": [...],
        "granularity": "scalar|single_row|row_per_entity|aggregated_groups"}.
        When absent, only the artifact-level boundary checks run.
    source_row_count:
        Optional population size for the coverage check.

    Returns a report dict:
        {"artifact": <full Artifact dict>,
         "hard_issues": [...],   # definite problems worth a repair round
         "soft_notes": [...],    # ±1 column questions, advisory
         "status": "verified" | "suspect"}
    """
    artifact = Artifact(
        kind="table", path=str(path), stage="delivery",
        schema=read_table_schema(path),
    )
    verify_table_artifact(artifact, source_row_count=source_row_count)

    hard_issues: list[str] = list(artifact.verification.issues)
    soft_notes: list[str] = []

    if contract:
        asked = [str(c).strip() for c in (contract.get("asked_columns") or []) if str(c).strip()]
        schema = artifact.schema
        delivered = list(schema.get("columns") or [])
        rows = schema.get("row_count") or 0
        granularity = str(contract.get("granularity") or "").strip().lower()

        if asked and len(delivered) < len(asked):
            hard_issues.append(
                f"the question requires {len(asked)} column(s) {asked}, "
                f"but the file has {len(delivered)} column(s) {delivered}"
            )
        elif asked and len(delivered) - len(asked) >= 2:
            hard_issues.append(
                f"the question asks for {len(asked)} column(s) {asked}, "
                f"but the file has {len(delivered)} — surplus columns are "
                "usually IDs/codes/intermediate values"
            )
        elif asked and len(delivered) - len(asked) == 1:
            soft_notes.append(
                f"file has {len(delivered)} columns {delivered}, question "
                f"reads like {len(asked)} ({asked}) — confirm the extra "
                "column is genuinely asked for"
            )

        if granularity == "scalar" and rows > 1:
            hard_issues.append(
                f"the question asks for a single value, but the file has {rows} rows"
            )
        if granularity == "single_row" and rows > 1:
            hard_issues.append(
                f"the question asks for one record, but the file has {rows} rows"
            )
        if rows == 0 and granularity not in ("scalar", ""):
            soft_notes.append("the file has no data rows; confirm the filter was not over-strict")

    return {
        "artifact": artifact.to_dict(),
        "hard_issues": hard_issues,
        "soft_notes": soft_notes,
        "status": "suspect" if hard_issues else "verified",
    }
