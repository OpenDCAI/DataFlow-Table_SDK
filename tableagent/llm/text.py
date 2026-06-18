from typing import List, Dict, Any, Optional
from langchain_core.messages import BaseMessage,AIMessage
from langchain_openai import ChatOpenAI

from .base import BaseLLMCaller
from tableagent.logger import get_logger

log = get_logger(__name__)


def _get_compatible_chat_openai():
    """延迟导入 CompatibleChatOpenAI 以避免循环依赖"""
    from tableagent.core.base_agent import CompatibleChatOpenAI
    return CompatibleChatOpenAI


def extract_token_usage_from_response(response: AIMessage) -> Optional[Dict[str, int]]:
    """
    从 LangChain AIMessage 中提取 token 使用信息
    
    Args:
        response: LangChain AIMessage 对象
        
    Returns:
        Token 使用信息字典 {"prompt": x, "completion": y, "total": z} 或 None
    """
    token_info = None
    
    # 方法 1: 从 usage_metadata 提取 (LangChain 0.1.0+)
    if hasattr(response, 'usage_metadata') and response.usage_metadata:
        usage = response.usage_metadata
        if 'input_tokens' in usage and 'output_tokens' in usage:
            token_info = {
                "prompt": usage.get('input_tokens', 0),
                "completion": usage.get('output_tokens', 0),
                "total": usage.get('input_tokens', 0) + usage.get('output_tokens', 0)
            }
        elif 'prompt_tokens' in usage and 'completion_tokens' in usage:
            token_info = {
                "prompt": usage.get('prompt_tokens', 0),
                "completion": usage.get('completion_tokens', 0),
                "total": usage.get('prompt_tokens', 0) + usage.get('completion_tokens', 0)
            }
    
    # 方法 2: 从 response_metadata 提取
    if not token_info and response.response_metadata:
        metadata = response.response_metadata
        
        # OpenAI 格式
        if 'token_usage' in metadata:
            usage = metadata['token_usage']
            token_info = {
                "prompt": usage.get('prompt_tokens', 0),
                "completion": usage.get('completion_tokens', 0),
                "total": usage.get('total_tokens', 0)
            }
        # 其他格式
        elif 'usage' in metadata:
            usage = metadata['usage']
            token_info = {
                "prompt": usage.get('prompt_tokens', 0),
                "completion": usage.get('completion_tokens', 0),
                "total": usage.get('total_tokens', 0)
            }
    
    # 方法 3: 从 llm_output 提取 (旧版本)
    if not token_info and hasattr(response, 'llm_output') and response.llm_output:
        llm_output = response.llm_output
        if 'token_usage' in llm_output:
            usage = llm_output['token_usage']
            token_info = {
                "prompt": usage.get('prompt_tokens', 0),
                "completion": usage.get('completion_tokens', 0),
                "total": usage.get('total_tokens', 0)
            }
    
    if token_info:
        log.debug(f"[extract_token_usage] 从响应中提取到 token 信息: {token_info}")
    
    return token_info


class TextLLMCaller(BaseLLMCaller):
    """文本LLM调用器 - 原有实现"""
    
    async def call(self, messages: List[BaseMessage], bind_post_tools: bool = False) -> AIMessage:
        log.info(f"TextLLM调用，模型: {self.model_name}")
        
        CompatibleChatOpenAI = _get_compatible_chat_openai()
        llm = CompatibleChatOpenAI(
            openai_api_base=self.state.request.chat_api_url,
            openai_api_key=self.state.request.api_key,
            model_name=self.model_name,
            temperature=self.temperature,
            # max_tokens=self.max_tokens,
        )
        
        # 绑定工具（如果需要）
        if bind_post_tools and self.tool_manager:
            from langchain_core.tools import Tool
            tools = self.tool_manager.get_post_tools("current_role")  # 需要传入角色名
            if tools:
                llm = llm.bind_tools(tools, tool_choice=self.tool_mode)
                log.info(f"为LLM绑定了 {len(tools)} 个工具")
        
        response = await llm.ainvoke(messages)
        
        # 提取并记录 token 使用信息
        token_usage = extract_token_usage_from_response(response)
        if token_usage:
            log.info(f"Token 使用: {token_usage}")
        else:
            # 如果API没有返回token信息，自动计算
            from tableagent.trajectory.token_calculator import TokenCalculator
            calculator = TokenCalculator(self.model_name)
            messages_dict = [{"role": msg.type, "content": msg.content} for msg in messages]
            token_usage = calculator.calculate_from_dict(messages_dict, response.content)
            log.info(f"Token 使用 (自动计算): {token_usage}")
            
        # 如果有 trajectory collector，记录 token 使用
        if hasattr(self.state, 'trajectory_collector') and self.state.trajectory_collector:
            self.state.trajectory_collector.on_llm_call(
                model=self.model_name,
                messages=[{"role": msg.type, "content": msg.content} for msg in messages],
                response=response.content,
                token_usage=token_usage,
                temperature=self.temperature
            )
        
        return response