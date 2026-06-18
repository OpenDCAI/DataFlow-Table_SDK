"""
VLM (Visual Language Model) strategy
"""

from typing import Any, Dict, TYPE_CHECKING

from tableagent.strategies.base import ExecutionStrategy
from tableagent.logger import get_logger

if TYPE_CHECKING:
    from tableagent.core.base_agent import BaseAgent
    from tableagent.state import MainState

log = get_logger(__name__)


class VLMStrategy(ExecutionStrategy):
    """视觉语言模型策略"""
    
    async def execute(self, state: "MainState", **kwargs) -> Dict[str, Any]:
        log.info(f"[VLMStrategy] 执行 {self.agent.role_name} VLM模式: {self.config.vlm_mode}")
        
        vlm_config = {
            "mode": self.config.vlm_mode,
            "image_detail": self.config.image_detail,
            "max_image_size": self.config.max_image_size,
            **self.config.additional_params
        }

        self.agent.vlm_config.update(vlm_config)
        self.agent.model_name = self.config.model_name
        self.agent.temperature = self.config.temperature
        self.agent.max_tokens = self.config.max_tokens

        log.info(f"VLMStrategy 执行 {self.agent.role_name} VLM模式: {self.agent.vlm_config} + {kwargs},self.config={self.config}")
        result = await self.agent._execute_vlm(state, **kwargs)
        log.critical(f"VLMStrategy 执行 {self.agent.role_name} VLM模式结果: {result}")
        
        return result


__all__ = ['VLMStrategy']
