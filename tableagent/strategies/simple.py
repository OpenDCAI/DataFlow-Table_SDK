"""
Simple and Validation Retry strategies
"""

from typing import Any, Dict, TYPE_CHECKING

from tableagent.strategies.base import ExecutionStrategy
from tableagent.logger import get_logger

if TYPE_CHECKING:
    from tableagent.core.base_agent import BaseAgent
    from tableagent.state import MainState

log = get_logger(__name__)


class SimpleStrategy(ExecutionStrategy):
    """简单模式策略"""
    
    async def execute(self, state: "MainState", **kwargs) -> Dict[str, Any]:
        log.info(f"[SimpleStrategy] 执行 {self.agent.role_name}")
        pre_tool_results = await self.agent.execute_pre_tools(state)
        result = await self.agent.process_simple_mode(state, pre_tool_results)
        return result


class ValidationRetryStrategy(ExecutionStrategy):
    """验证重试模式策略（原ReactStrategy）- 带验证的循环调用，验证失败则重试"""

    async def execute(self, state: "MainState", **kwargs) -> Dict[str, Any]:
        log.info(f"[ValidationRetryStrategy] 执行 {self.agent.role_name}，最大重试: {self.config.max_retries}")
        
        if self.config.validators:
            original_validators = self.agent.get_react_validators
            def custom_validators():
                return original_validators() + self.config.validators
            self.agent.get_react_validators = custom_validators
        
        pre_tool_results = await self.agent.execute_pre_tools(state)
        
        original_retries = self.agent.react_max_retries
        self.agent.react_max_retries = self.config.max_retries
        
        result = await self.agent.process_react_mode(state, pre_tool_results)
        
        self.agent.react_max_retries = original_retries
        return result


__all__ = ['SimpleStrategy', 'ValidationRetryStrategy']
