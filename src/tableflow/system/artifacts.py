"""Typed artifact registry — the contract layer between stages.

Every stage publishes its product as an Artifact carrying schema, provenance
and a verification verdict. Downstream stages and the router consume Artifacts
(and can see their verification status) instead of bare file paths, so a
wrong-universe or junk product is visible at the handoff boundary — the
point where it is cheapest to catch (measured: task_33/371 extracted a wrong
universe, every downstream stage then faithfully "verified" the final wrong
answer because nothing between stages ever checked anything).

The boundary checks are deliberately deterministic and cheap: pure local I/O
over the produced file plus facts the stage already knows (source row count,
query shape). No LLM calls happen here — LLM-grade verification stays at the
delivery audit.
"""

from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any


@dataclass
class ArtifactVerification:
    """Deterministic verdict attached to an artifact at publish time."""

    status: str = "pending"  # pending | verified | suspect
    issues: list[str] = field(default_factory=list)

    def fail(self, issue: str) -> None:
        self.status = "suspect"
        if issue not in self.issues:
            self.issues.append(issue)


@dataclass
class Artifact:
    """A typed intermediate product published by a stage."""

    kind: str                     # "table" | "folder" | "chart" | "insights"
    path: str
    stage: str                    # producing stage name
    schema: dict[str, Any] = field(default_factory=dict)
    # Where the data came from: source files, query, upstream artifacts.
    provenance: dict[str, Any] = field(default_factory=dict)
    verification: ArtifactVerification = field(default_factory=ArtifactVerification)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def summary_line(self) -> str:
        """One-line, router-facing description with the verdict visible."""
        cols = self.schema.get("columns")
        rows = self.schema.get("row_count")
        shape = f"{rows} rows x {len(cols) if cols else '?'} cols" if rows is not None else ""
        verdict = (
            "VERIFIED" if self.verification.status == "verified"
            else "SUSPECT" if self.verification.status == "suspect"
            else "pending"
        )
        line = f"[{self.stage}:{self.kind}] {Path(self.path).name} {shape} — {verdict}"
        if self.verification.issues:
            line += " (" + "; ".join(self.verification.issues[:2]) + ")"
        return line


# ----------------------------------------------------------------------
# Schema + boundary checks (pure local I/O, no LLM)
# ----------------------------------------------------------------------

def read_table_schema(path: str | Path, *, max_preview_rows: int = 3) -> dict[str, Any]:
    """Cheap structural read of a tabular file (csv/tsv)."""
    p = Path(path)
    try:
        with p.open(encoding="utf-8-sig", errors="replace", newline="") as fh:
            reader = csv.reader(fh)
            header = next(reader, None) or []
            rows = []
            for i, row in enumerate(reader):
                if i >= max_preview_rows:
                    # count the rest without keeping them
                    rest = sum(1 for _ in reader)
                    rows_total = i + 1 + rest
                    break
                rows.append(row)
            else:
                rows_total = len(rows)
        ragged = any(len(r) != len(header) for r in rows)
        empty_cells = sum(
            1
            for r in rows
            for c in r
            if c is None or not str(c).strip()
        )
        cell_total = max(1, sum(len(r) for r in rows))
        return {
            "columns": [h.strip() for h in header],
            "row_count": rows_total,
            "preview": rows,
            "ragged_rows": ragged,
            "empty_cell_fraction_first_rows": round(empty_cells / cell_total, 3),
        }
    except Exception as exc:
        return {"error": f"unreadable: {exc}"}


_JUNK_CELL_PATTERNS = (
    "api error",
    "failed to authenticate",
    "content block not found",
    "预扣费额度失败",
)


def _junk_in_preview(schema: dict[str, Any]) -> bool:
    for row in schema.get("preview") or []:
        for cell in row:
            low = str(cell).lower()
            if any(p in low for p in _JUNK_CELL_PATTERNS):
                return True
    return False


def verify_table_artifact(
    artifact: Artifact,
    *,
    source_row_count: int | None = None,
) -> None:
    """Deterministic boundary checks for a tabular artifact.

    Checks run in order of measured failure frequency; each appends a
    concrete issue to the verification record. The verdict is advisory by
    design — it must stay strictly looser than any downstream grader —
    but the router prompt instructs the agent to resolve SUSPECT artifacts
    before building on them.
    """
    v = artifact.verification
    schema = artifact.schema

    if schema.get("error"):
        v.fail(f"unreadable table: {schema['error']}")
        return

    # 1. Junk/error text shipped as data (measured: API-error strings and
    #    model narration written into deliveries during gateway outages).
    if _junk_in_preview(schema):
        v.fail("preview cells contain error text, not data")

    # 2. Non-rectangular rows break every downstream CSV consumer.
    if schema.get("ragged_rows"):
        v.fail("non-rectangular rows (cell count differs from header)")

    # 3. Universe coverage: a far-smaller-than-source extract usually means
    #    the join/filter silently dropped most of the population (measured:
    #    task_33, 989 of 12962 funds). Only meaningful when the question
    #    plausibly wants the whole population; the router judges intent.
    rows = schema.get("row_count")
    if (
        source_row_count
        and isinstance(rows, int)
        and rows < source_row_count * 0.8
        and rows > 0
    ):
        v.fail(
            f"row count {rows} is <80% of source {source_row_count}; "
            "a join/filter may have dropped most of the population"
        )

    # 4. NULL-padded fake results (measured: single-row error columns and
    #    all-NULL columns masquerading as successful extractions).
    frac = schema.get("empty_cell_fraction_first_rows")
    if isinstance(frac, (int, float)) and rows and rows > 0 and frac >= 0.95:
        v.fail("first rows are almost entirely empty/NULL")

    if v.status == "pending":
        v.status = "verified"


# ----------------------------------------------------------------------
# Registry operations
# ----------------------------------------------------------------------

def publish(
    context: dict[str, Any],
    stage: str,
    kind: str,
    path: str,
    *,
    schema: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    source_row_count: int | None = None,
) -> Artifact:
    """Create, verify and register an artifact in the run-scoped registry."""
    artifact = Artifact(
        kind=kind,
        path=str(path),
        stage=stage,
        schema=schema if schema is not None else {},
        provenance=provenance or {},
    )
    if kind == "table" and Path(path).suffix.lower() in {".csv", ".tsv"}:
        if not artifact.schema:
            artifact.schema = read_table_schema(path)
        verify_table_artifact(artifact, source_row_count=source_row_count)
    else:
        # Folders/charts/insights carry stage-level facts only; no cheap
        # generic structural check exists for them yet.
        artifact.verification.status = "verified"

    registry: list[Artifact] = context.setdefault("artifact_registry", [])
    # Re-publishing the same path updates the existing entry (retry case).
    for i, existing in enumerate(registry):
        if existing.path == artifact.path:
            registry[i] = artifact
            break
    else:
        registry.append(artifact)
    context["latest_artifact"] = artifact
    return artifact


def latest(context: dict[str, Any], *, kind: str | None = None) -> Artifact | None:
    """Newest artifact of a kind whose file still exists."""
    for artifact in reversed(context.get("artifact_registry") or []):
        if kind and artifact.kind != kind:
            continue
        if Path(artifact.path).exists():
            return artifact
    return None


def routing_digest(context: dict[str, Any]) -> dict[str, Any]:
    """Serializable view of the registry for the result payload.

    This is what makes routing decisions auditable: the final result records
    every intermediate product with its provenance and verification verdict.
    """
    return {
        "artifacts": [a.to_dict() for a in context.get("artifact_registry") or []],
        "suspect_count": sum(
            1
            for a in context.get("artifact_registry") or []
            if a.verification.status == "suspect"
        ),
    }
