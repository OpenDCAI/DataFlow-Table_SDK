"""
Analysis State and Request definitions.
Uses Annotated累加器 (operator.add) for transparent, traceable state updates.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Annotated
import operator

from tableagent.state import MainState, MainRequest


# =============================================================================
# Request Definition
# =============================================================================


@dataclass
class AnalysisRequest(MainRequest):
    """Request parameters for the analysis workflow."""
    datasets: List[str] = field(default_factory=list)
    global_goal: str = ""
    output_mode: str = "concise"
    background_knowledge_pool: List[Dict[str, Any]] = field(default_factory=list)
    use_rag: bool = False
    branch_depth: int = 3
    max_questions: int = 3
    session_id: str = "default_session"
    model: str = ""
    score_threshold: float = 0.6
    operator_json_path: str = ""
    trajectory_dir: str = "./trajectories/analysis"


# =============================================================================
# State Definition
# =============================================================================


@dataclass
class AnalysisState(MainState):
    """
    Analysis workflow state containing shared data for all nodes.
    Key design: uses Annotated累加器 (operator.add) for intermediate products
    to ensure traceable state evolution.
    """
    request: AnalysisRequest = field(default_factory=AnalysisRequest)

    # ── Request parameter snapshots ─────────────────────────────────────────
    global_goal: str = ""
    output_mode: str = "concise"
    model: str = ""
    use_rag: bool = False
    branch_depth: int = 3
    max_questions: int = 3
    score_threshold: float = 0.6

    # ── Dataset registry ────────────────────────────────────────────────────
    data_registry: Dict[str, str] = field(default_factory=dict)
    """Maps dataset name → file path."""
    background_knowledge_pool: List[Dict[str, Any]] = field(default_factory=list)
    data_profiles: Dict[str, str] = field(default_factory=dict)
    """Maps dataset name → profiling report string."""
    data_schemas: Dict[str, List[Dict]] = field(default_factory=dict)
    """Maps dataset name → schema list (from get_schema())."""

    # ── Analysis results (Annotated累加器) ──────────────────────────────────
    raw_single_insights: Annotated[
        List[Dict[str, Any]], operator.add
    ] = field(default_factory=list)
    """
    Single-dataset insights accumulated per round.
    Format: {"agent_name": str, "question": str, "answer": str, "insight": str}
    """

    raw_crossover_insights: Annotated[
        List[Dict[str, Any]], operator.add
    ] = field(default_factory=list)
    """
    Cross-dataset insights (numerical computation results).
    Format: {"question": str, "result": str, "insight": str}
    """

    # ── Reasoning trace accumulator (NEW: key requirement) ─────────────────
    analysis_trace: Annotated[
        List[Dict[str, Any]], operator.add
    ] = field(default_factory=list)
    """
    Per-node agent reasoning traces for traceability.
    Format: {"node": str, "agent": str, "action": str, "output": Any, "timestamp": float}
    Synthesizer can trace each insight back to its source.
    """

    # ── Hybrid scoring ──────────────────────────────────────────────────────
    objective_scores: Dict[str, float] = field(default_factory=dict)
    """Maps agent_name → objective score (0.0~1.0)."""
    semantic_scores: Dict[str, float] = field(default_factory=dict)
    """Maps agent_name → semantic relevance score (0.0~1.0)."""
    hybrid_scores: Dict[str, float] = field(default_factory=dict)
    """Maps agent_name → final weighted score."""
    formal_labels: Dict[str, str] = field(default_factory=dict)
    """Maps agent_name → 'Primary' or 'Secondary' from LLM classification."""

    # ── Annotation results ─────────────────────────────────────────────────
    annotated_reports: List[Dict[str, Any]] = field(default_factory=list)
    """
    Agent-to-agent cross-annotation results.
    Format: {"author_agent": str, "target_agent": str, "comment": str}
    """

    # ── Final synthesis results ────────────────────────────────────────────
    pred_insights: List[str] = field(default_factory=list)
    pred_summary: str = ""
    detailed_appendix: Dict[str, Any] = field(default_factory=dict)

    # ── Node feedback (reuses processing/state.py pattern) ─────────────────
    generated_codes: Annotated[
        List[str], operator.add
    ] = field(default_factory=list)
    """Each round of generated code (strings)."""

    error_logs: Annotated[
        List[str], operator.add
    ] = field(default_factory=list)
    """Each round of execution errors (strings)."""

    evaluation_feedbacks: Annotated[
        List[dict], operator.add
    ] = field(default_factory=list)
    """Each round of evaluation details (dicts)."""

    profiling_trace_summary: str = ""
    summarizing_trace_summary: str = ""
    execution_time: float = 0.0
    score: float = 0.0
    valid: bool = True
    attempts: int = 0

    # ── Output ──────────────────────────────────────────────────────────────
    output_files: List[str] = field(default_factory=list)
    """Generated file paths."""
    trajectory_path: Optional[str] = None
    success: bool = True
