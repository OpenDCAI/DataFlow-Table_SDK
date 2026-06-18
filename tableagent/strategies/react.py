"""
ReAct strategy
"""

from typing import Any, Dict, TYPE_CHECKING

from tableagent.strategies.base import ExecutionStrategy
from tableagent.logger import get_logger

if TYPE_CHECKING:
    from tableagent.core.base_agent import BaseAgent
    from tableagent.state import MainState

log = get_logger(__name__)


class ReactStrategy(ExecutionStrategy):
    """ReAct模式策略（原GraphStrategy）- 使用LangGraph的工具调用循环，真正的推理+行动"""

    async def execute(self, state: "MainState", **kwargs) -> Dict[str, Any]:
        log.info(f"[ReactStrategy] 执行 {self.agent.role_name} ReAct模式")
        pre_tool_results = await self.agent.execute_pre_tools(state)
        
        post_tools = self.agent.get_post_tools()
        if not post_tools:
            log.warning("无后置工具，回退到简单模式")
            return await self.agent.process_simple_mode(state, pre_tool_results)
        
        result = await self.agent._execute_react_graph(state, pre_tool_results)
        return result


__all__ = ['ReactStrategy']
