"""
TableAgent - A table processing framework with LLM agents

TableAgent provides a comprehensive framework for table data processing,
including extraction, processing, and analysis workflows with LLM-powered agents.
"""

# Load optional project-level environment variables from `.env`.
# This is dependency-free and safe: it only reads from current project root.
try:
    from tableagent.env import load_project_env

    load_project_env(override=False)
except Exception:
    # Never fail import due to env loading issues.
    pass

__version__ = "1.0.0"

# Core exports - most commonly used
from tableagent.core.base_agent import BaseAgent
from tableagent.core.registry import AgentRegistry, register
from tableagent.core.configs import (
    BaseAgentConfig,
    SimpleConfig,
    ReactConfig,
    GraphConfig,
    VLMConfig,
    ParallelConfig,
    ExecutionMode,
)

from tableagent.state.base import MainState, MainRequest
from tableagent.llm.base import BaseLLMCaller
from tableagent.parsers.parsers import BaseParser
from tableagent.tools.manager import ToolManager
from tableagent.logger import get_logger

# Table processing workflows (imported lazily to avoid circular imports)
# from tableflows.extraction import TableExtractor
# from tableflows.processing import TableProcessor
# from tableflows.analysis import TableAnalyzer

__all__ = [
    # Core
    "BaseAgent",
    "AgentRegistry",
    "register",
    # Configs
    "BaseAgentConfig",
    "SimpleConfig",
    "ReactConfig",
    "GraphConfig",
    "VLMConfig",
    "ParallelConfig",
    "ExecutionMode",
    # State
    "MainState",
    "MainRequest",
    # Infrastructure
    "BaseLLMCaller",
    "BaseParser",
    "ToolManager",
    "get_logger",
    # Table Workflows (import directly from tableflows to avoid circular imports)
    # "TableExtractor",
    # "TableProcessor",
    # "TableAnalyzer",
]
