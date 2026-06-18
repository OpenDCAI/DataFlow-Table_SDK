"""
Parallel execution strategy
"""

from typing import Any, Dict, TYPE_CHECKING

from tableagent.strategies.base import ExecutionStrategy
from tableagent.logger import get_logger

if TYPE_CHECKING:
    from tableagent.core.base_agent import BaseAgent
    from tableagent.state import MainState

log = get_logger(__name__)


class ParallelStrategy(ExecutionStrategy):
    """并行模式策略"""
    
    async def execute(self, state: "MainState", **kwargs) -> Dict[str, Any]:
        log.info(f"[ParallelStrategy] 执行 {self.agent.role_name}，并行度限制: {self.config.concurrency_limit}")
        
        pre_tool_results = await self.agent.execute_pre_tools(state)
        
        if "parallel_items" not in pre_tool_results and isinstance(pre_tool_results, list):
            pre_tool_results = {"parallel_items": pre_tool_results}
        
        return await self.agent.process_parallel_mode(state, pre_tool_results)


__all__ = ['ParallelStrategy']
