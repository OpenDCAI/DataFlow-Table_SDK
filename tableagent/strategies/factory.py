"""
Strategy factory for creating execution strategies
"""

import warnings
from typing import Any, TYPE_CHECKING

from tableagent.strategies.base import ExecutionStrategy
from tableagent.strategies.simple import SimpleStrategy, ValidationRetryStrategy
from tableagent.strategies.react import ReactStrategy
from tableagent.strategies.vlm import VLMStrategy
from tableagent.strategies.parallel import ParallelStrategy
from tableagent.strategies.planning import PlanSolveStrategy, PlanExecuteStrategy

if TYPE_CHECKING:
    from tableagent.core.base_agent import BaseAgent


class StrategyFactory:
    """策略工厂"""

    _strategies = {
        "simple": SimpleStrategy,
        "validation_retry": ValidationRetryStrategy,
        "react": ReactStrategy,
        "vlm": VLMStrategy,
        "parallel": ParallelStrategy,
        "plan_solve": PlanSolveStrategy,
        "plan_execute": PlanExecuteStrategy,
    }

    @classmethod
    def create(cls, mode: str, agent: "BaseAgent", config: Any) -> ExecutionStrategy:
        if mode.lower() == "graph":
            warnings.warn(
                "mode='graph' 已废弃，请使用 mode='react'。将在未来版本中移除。",
                DeprecationWarning,
                stacklevel=2
            )
            mode = "react"

        strategy_cls = cls._strategies.get(mode.lower())
        if not strategy_cls:
            raise ValueError(f"不支持的执行模式: {mode}，可选: {list(cls._strategies.keys())}")
        return strategy_cls(agent, config)
    
    @classmethod
    def register(cls, mode: str, strategy_cls: type):
        """注册自定义策略"""
        cls._strategies[mode.lower()] = strategy_cls


__all__ = ['StrategyFactory']
