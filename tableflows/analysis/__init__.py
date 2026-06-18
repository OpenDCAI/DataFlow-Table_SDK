"""
DataFlow-Table Analysis Module

Multi-dataset deep insight discovery workflow.
Based on LangGraph state machine orchestration with multiple agents.
"""

from tableflows.analysis.state import AnalysisState, AnalysisRequest
from tableflows.analysis.runner import (
    AnalysisRunner,
    AnalysisResult,
    AnalysisConfig,
)
from tableflows.analysis.runner import run as run_analysis
from tableflows.analysis.workflow import AnalysisWorkflow

__all__ = [
    "AnalysisState",
    "AnalysisRequest",
    "AnalysisRunner",
    "AnalysisResult",
    "AnalysisConfig",
    "AnalysisWorkflow",
    "run_analysis",
]
