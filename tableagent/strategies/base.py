"""
Execution strategy base class
"""

from abc import ABC, abstractmethod
from typing import Any, Dict, TYPE_CHECKING

if TYPE_CHECKING:
    from tableagent.core.base_agent import BaseAgent
    from tableagent.state import MainState


class ExecutionStrategy(ABC):
    """执行策略基类"""
    
    def __init__(self, agent: "BaseAgent", config: Any):
        self.agent = agent
        self.config = config
    
    @abstractmethod
    async def execute(self, state: "MainState", **kwargs) -> Dict[str, Any]:
        """执行策略的核心方法"""
        pass


__all__ = ['ExecutionStrategy']
