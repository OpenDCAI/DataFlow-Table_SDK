from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any


PATTERNS = {
    "benchmark_name": re.compile(r"RITBench|SpreadsheetBench|benchmark", re.IGNORECASE),
    "oracle_term": re.compile(r"\b(?:gold|golden|expected[_ ]?(?:output|answer)|answer_position)\b", re.IGNORECASE),
    "script_replay": re.compile(r"script[_ ]?replay|experience[_ ]?replay", re.IGNORECASE),
    "task_identity_branch": re.compile(r"task[_ ]?id\s*(?:==|in)|T\d{3}", re.IGNORECASE),
    "phrase_trigger": re.compile(r"_mentions_[A-Za-z0-9_]+|task_objective.*(?: in |startswith|re\.search)", re.IGNORECASE),
}


def audit_processing_core(source_root: str | Path, output_path: str | Path) -> dict[str, Any]:
    root = Path(source_root).expanduser().resolve()
    findings: list[dict[str, Any]] = []
    for path in root.rglob("*.py"):
        relative = path.relative_to(root).as_posix()
        for line_number, line in enumerate(path.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            for kind, pattern in PATTERNS.items():
                if not pattern.search(line):
                    continue
                severity, disposition = _classify(relative, kind)
                findings.append(
                    {
                        "kind": kind,
                        "severity": severity,
                        "disposition": disposition,
                        "file": relative,
                        "line": line_number,
                        "preview": line.strip()[:240],
                    }
                )
    counts = Counter((item["severity"], item["kind"]) for item in findings)
    report = {
        "schema_version": "tableflow.processing.core-audit.v1",
        "source_root": str(root),
        "policy_for_formal_run": {
            "script_replay_enabled": False,
            "public_finalizer_mode": "off",
            "oracle_runtime_access": False,
        },
        "counts": {f"{severity}:{kind}": count for (severity, kind), count in sorted(counts.items())},
        "findings": findings,
    }
    output = Path(output_path)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def _classify(relative: str, kind: str) -> tuple[str, str]:
    normalized = relative.lower()
    if "/finalizers/workbook/parts/" in f"/{normalized}" and kind == "phrase_trigger":
        return "high", "disabled_in_formal_run_by_public_finalizer_mode_off"
    if "/memory/" in f"/{normalized}" and kind == "script_replay":
        return "high", "disabled_in_formal_run_by_script_replay_false"
    if kind in {"oracle_term", "task_identity_branch"} and "/runtime/" in f"/{normalized}":
        return "review", "inspect_for_runtime_data_flow"
    return "info", "reference_or_guardrail_requires_context"
