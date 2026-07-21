"""Evidence registry: link insights to charts, tool calls, and source files.

`CitationStore` is a process-local accumulator. The orchestrator builds one
per run; the `cite_evidence` MCP tool appends to it; `report_builder`
consumes it to render a "Sources" / "数据溯源" section per insight.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from claude_agent_sdk import tool


CITATION_PATH_ENV = "INSIGHT_SDK_CITATION_PATH"
DEFAULT_CITATION_PATH = "./_charts/citations.json"


@dataclass
class Citation:
    insight: str
    insight_type: str = ""  # Optional question-specific topic/section.
    chart_ids: List[str] = field(default_factory=list)
    sources: List[str] = field(default_factory=list)
    tool_calls: List[str] = field(default_factory=list)
    method: str = ""
    confidence: str = ""  # high | medium | low (auto-derived from stats)
    confidence_score: int = 0
    confidence_breakdown: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def score_citation(stats: Dict[str, Any]) -> Dict[str, Any]:
    """Compute a 0-5 confidence score from raw statistics.

    Scoring rubric (each rule contributes 1 point):
      - n_sample >= 1000               sample size adequate
      - direct_aggregation == True     value comes from sum/mean/count, not a
                                       derived ratio that depends on window choice
      - cross_checked == True          at least two tools / sources agree
      - effect_strong == True          |r| >= 0.5 or |delta_pp| >= 5
      - window_stable == True          changing the ±1 year endpoint does not
                                       flip the conclusion sign

    Returns {"confidence": "high|medium|low", "score": int,
             "breakdown": [str, ...]}.
    """
    score = 0
    breakdown: List[str] = []
    n = int(stats.get("n_sample") or 0)
    if n >= 1000:
        score += 1; breakdown.append(f"n={n} ≥ 1000")
    elif n:
        breakdown.append(f"n={n} < 1000")
    if stats.get("direct_aggregation"):
        score += 1; breakdown.append("直接聚合")
    else:
        breakdown.append("派生指标")
    if stats.get("cross_checked"):
        score += 1; breakdown.append("跨工具/源已核对")
    r = stats.get("correlation")
    delta = stats.get("delta_pp")
    if (r is not None and abs(float(r)) >= 0.5) or (
        delta is not None and abs(float(delta)) >= 5
    ):
        score += 1
        if r is not None:
            breakdown.append(f"|r|={abs(float(r)):.2f} ≥ 0.5")
        elif delta is not None:
            breakdown.append(f"|Δ|={abs(float(delta)):.1f}pp ≥ 5")
    elif r is not None:
        breakdown.append(f"|r|={abs(float(r)):.2f} < 0.5")
    elif delta is not None:
        breakdown.append(f"|Δ|={abs(float(delta)):.1f}pp < 5")
    if stats.get("window_stable"):
        score += 1; breakdown.append("窗口稳健")
    if score >= 4:
        label = "high"
    elif score >= 2:
        label = "medium"
    else:
        label = "low"
    return {"confidence": label, "score": score, "breakdown": breakdown}


class CitationStore:
    _lock = threading.Lock()

    def __init__(self, path: str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.records: List[Citation] = []
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    payload = json.load(fh)
                self.records = [Citation(**rec) for rec in payload.get("records", [])]
            except Exception:
                self.records = []

    def add(self, citation: Citation) -> None:
        with self._lock:
            self.records.append(citation)
            self._flush()

    def all(self) -> List[Citation]:
        return list(self.records)

    def _flush(self) -> None:
        payload = {"records": [r.to_dict() for r in self.records]}
        with open(self.path, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2, default=str)

    def reset(self) -> None:
        with self._lock:
            self.records = []
            self._flush()


def active_store(path: Optional[str] = None) -> CitationStore:
    chosen = path or os.environ.get(CITATION_PATH_ENV) or DEFAULT_CITATION_PATH
    return CitationStore(chosen)


def _split(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [s.strip() for s in str(value).split(",") if s.strip()]


@tool(
    "cite_evidence",
    "Register a finding->evidence mapping. Pass the finding text, an optional "
    "question-specific topic in type, comma-separated chart_ids, "
    "sources (filenames), tool_calls (ids), method, plus the raw stats used "
    "to derive the confidence score: n_sample (int), direct_aggregation "
    "(bool), cross_checked (bool), correlation (float, optional), delta_pp "
    "(float, optional), window_stable (bool). Confidence (high/medium/low) "
    "is computed by score_citation(); manual override via confidence_override.",
    {"insight": str, "type": str, "chart_ids": str, "sources": str,
     "tool_calls": str, "method": str, "n_sample": int,
     "direct_aggregation": bool, "cross_checked": bool, "correlation": float,
     "delta_pp": float, "window_stable": bool, "confidence_override": str},
)
async def cite_evidence_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    text = (args.get("insight") or "").strip()
    if not text:
        return {
            "content": [{"type": "text", "text": "ERROR: insight is required"}],
            "isError": True,
        }
    stats = {
        "n_sample": args.get("n_sample"),
        "direct_aggregation": bool(args.get("direct_aggregation")),
        "cross_checked": bool(args.get("cross_checked")),
        "correlation": args.get("correlation"),
        "delta_pp": args.get("delta_pp"),
        "window_stable": bool(args.get("window_stable")),
    }
    scored = score_citation(stats)
    override = (args.get("confidence_override") or "").strip().lower()
    confidence = override if override in {"high", "medium", "low"} else scored["confidence"]
    citation = Citation(
        insight=text,
        insight_type=(args.get("type") or "").strip(),
        chart_ids=_split(args.get("chart_ids")),
        sources=_split(args.get("sources")),
        tool_calls=_split(args.get("tool_calls")),
        method=(args.get("method") or "").strip(),
        confidence=confidence,
        confidence_score=int(scored["score"]),
        confidence_breakdown=list(scored["breakdown"]),
    )
    store = active_store()
    store.add(citation)
    return {
        "content": [
            {"type": "text", "text": json.dumps(citation.to_dict(), ensure_ascii=False)}
        ]
    }
