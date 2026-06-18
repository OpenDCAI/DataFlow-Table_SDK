"""
Token 计算器 - 支持多种 LLM 的 token 计算

提供以下功能：
1. 计算文本的 token 数量
2. 支持多种模型的 tokenizer
3. 自动检测模型类型并选择合适的 tokenizer
4. 统计 prompt、completion 和总 token 数
"""

import tiktoken
from typing import Dict, List, Optional, Union
from dataclasses import dataclass, field

from tableagent.logger import get_logger

log = get_logger(__name__)


@dataclass
class TokenUsage:
    """Token 使用统计"""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    
    def to_dict(self) -> Dict[str, int]:
        return {
            "prompt": self.prompt_tokens,
            "completion": self.completion_tokens,
            "total": self.total_tokens
        }
    
    def add(self, other: 'TokenUsage') -> 'TokenUsage':
        """累加 token 使用量"""
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens
        )


class TokenCalculator:
    """
    Token 计算器
    
    支持的模型：
    - OpenAI 模型: gpt-4, gpt-3.5-turbo, gpt-4o 等
    - Claude 模型: claude-3, claude-2 等（使用近似计算）
    - 其他模型: 使用通用近似计算
    """
    
    # 模型到 tokenizer 的映射
    MODEL_TO_ENCODING = {
        # GPT-4 系列
        "gpt-4": "cl100k_base",
        "gpt-4-32k": "cl100k_base",
        "gpt-4-turbo": "cl100k_base",
        "gpt-4-turbo-preview": "cl100k_base",
        "gpt-4o": "cl100k_base",
        "gpt-4o-mini": "cl100k_base",
        
        # GPT-3.5 系列
        "gpt-3.5-turbo": "cl100k_base",
        "gpt-3.5-turbo-16k": "cl100k_base",
        
        # Claude 系列（使用近似计算）
        "claude-3": "cl100k_base",
        "claude-3-opus": "cl100k_base",
        "claude-3-sonnet": "cl100k_base",
        "claude-3-haiku": "cl100k_base",
        "claude-2": "cl100k_base",
        "claude-2.1": "cl100k_base",
        
        # 默认
        "default": "cl100k_base",
    }
    
    def __init__(self, model: str = "gpt-4"):
        """
        初始化 Token 计算器
        
        Args:
            model: 模型名称
        """
        self.model = model
        self.encoding_name = self._get_encoding_name(model)
        self.encoding = tiktoken.get_encoding(self.encoding_name)
        
        log.debug(f"[TokenCalculator] 初始化完成，模型: {model}, 编码: {self.encoding_name}")
    
    def _get_encoding_name(self, model: str) -> str:
        """获取模型的编码名称"""
        model_lower = model.lower()
        
        for model_prefix, encoding in self.MODEL_TO_ENCODING.items():
            if model_prefix in model_lower:
                return encoding
        
        return self.MODEL_TO_ENCODING["default"]
    
    def count_tokens(self, text: str) -> int:
        """
        计算文本的 token 数量
        
        Args:
            text: 要计算的文本
            
        Returns:
            token 数量
        """
        if not text:
            return 0
        
        try:
            tokens = self.encoding.encode(text)
            return len(tokens)
        except Exception as e:
            log.warning(f"[TokenCalculator] token 计算失败: {e}，使用近似计算")
            # 近似计算：英文约 4 字符/token，中文约 1.5 字符/token
            return self._approximate_count(text)
    
    def _approximate_count(self, text: str) -> int:
        """近似 token 计算"""
        chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
        other_chars = len(text) - chinese_chars
        return int(chinese_chars / 1.5 + other_chars / 4)
    
    def count_messages_tokens(self, messages: List[Dict[str, str]]) -> int:
        """
        计算消息列表的 token 数量
        
        Args:
            messages: 消息列表，格式 [{"role": "...", "content": "..."}]
            
        Returns:
            token 数量
        """
        total = 0
        for message in messages:
            content = message.get("content", "")
            total += self.count_tokens(content)
            # 每条消息有一些固定开销
            total += 4  # role, content 等字段的开销
        
        return total
    
    def calculate_usage(self, 
                       messages: List[Dict[str, str]], 
                       response: str) -> TokenUsage:
        """
        计算 token 使用量
        
        Args:
            messages: 输入消息列表
            response: LLM 响应
            
        Returns:
            TokenUsage 对象
        """
        prompt_tokens = self.count_messages_tokens(messages)
        completion_tokens = self.count_tokens(response)
        total_tokens = prompt_tokens + completion_tokens
        
        return TokenUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens
        )
    
    def calculate_from_dict(self, 
                           messages_in: List[Dict[str, str]], 
                           response: str,
                           model: Optional[str] = None) -> Dict[str, int]:
        """
        从字典计算 token 使用量（兼容现有接口）
        
        Args:
            messages_in: 输入消息
            response: 响应
            model: 模型名称（可选，用于覆盖初始化时的模型）
            
        Returns:
            {"prompt": x, "completion": y, "total": z}
        """
        if model and model != self.model:
            calculator = TokenCalculator(model)
            usage = calculator.calculate_usage(messages_in, response)
        else:
            usage = self.calculate_usage(messages_in, response)
        
        return usage.to_dict()
    
    def estimate_cost(self, usage: TokenUsage) -> Dict[str, float]:
        """
        估算成本（美元）
        
        Args:
            usage: Token 使用量
            
        Returns:
            {"prompt_cost": x, "completion_cost": y, "total_cost": z}
        """
        # 价格（每 1M tokens，美元）
        PRICING = {
            "gpt-4": {"prompt": 30.0, "completion": 60.0},
            "gpt-4-turbo": {"prompt": 10.0, "completion": 30.0},
            "gpt-4o": {"prompt": 5.0, "completion": 15.0},
            "gpt-4o-mini": {"prompt": 0.15, "completion": 0.60},
            "gpt-3.5-turbo": {"prompt": 0.5, "completion": 1.5},
            "claude-3-opus": {"prompt": 15.0, "completion": 75.0},
            "claude-3-sonnet": {"prompt": 3.0, "completion": 15.0},
            "claude-3-haiku": {"prompt": 0.25, "completion": 1.25},
        }
        
        pricing = PRICING.get(self.model, PRICING["gpt-4o"])
        
        prompt_cost = (usage.prompt_tokens / 1_000_000) * pricing["prompt"]
        completion_cost = (usage.completion_tokens / 1_000_000) * pricing["completion"]
        total_cost = prompt_cost + completion_cost
        
        return {
            "prompt_cost": prompt_cost,
            "completion_cost": completion_cost,
            "total_cost": total_cost
        }


class TokenAggregator:
    """
    Token 聚合器 - 用于汇总多个 LLM 调用的 token 使用量
    """
    
    def __init__(self):
        self.total_usage = TokenUsage()
        self.model_usage: Dict[str, TokenUsage] = {}
        self.call_count = 0
    
    def add_usage(self, usage: Union[TokenUsage, Dict[str, int]], model: str = "unknown"):
        """
        添加 token 使用量
        
        Args:
            usage: TokenUsage 对象或字典
            model: 模型名称
        """
        if isinstance(usage, dict):
            usage = TokenUsage(
                prompt_tokens=usage.get("prompt", 0),
                completion_tokens=usage.get("completion", 0),
                total_tokens=usage.get("total", 0)
            )
        
        self.total_usage = self.total_usage.add(usage)
        
        if model not in self.model_usage:
            self.model_usage[model] = TokenUsage()
        self.model_usage[model] = self.model_usage[model].add(usage)
        
        self.call_count += 1
    
    def get_total(self) -> TokenUsage:
        """获取总 token 使用量"""
        return self.total_usage
    
    def get_by_model(self) -> Dict[str, Dict[str, int]]:
        """按模型获取 token 使用量"""
        return {model: usage.to_dict() for model, usage in self.model_usage.items()}
    
    def get_summary(self) -> Dict[str, any]:
        """获取汇总信息"""
        return {
            "total_tokens": self.total_usage.to_dict(),
            "by_model": self.get_by_model(),
            "call_count": self.call_count
        }
    
    def reset(self):
        """重置统计"""
        self.total_usage = TokenUsage()
        self.model_usage = {}
        self.call_count = 0


def get_token_calculator(model: str = "gpt-4") -> TokenCalculator:
    """
    获取 Token 计算器实例
    
    Args:
        model: 模型名称
        
    Returns:
        TokenCalculator 实例
    """
    return TokenCalculator(model)


def calculate_tokens(text: str, model: str = "gpt-4") -> int:
    """
    快捷函数：计算文本的 token 数量
    
    Args:
        text: 文本
        model: 模型名称
        
    Returns:
        token 数量
    """
    calculator = get_token_calculator(model)
    return calculator.count_tokens(text)


def print_token_statistics(aggregator: TokenAggregator) -> None:
    """
    打印 token 使用统计信息
    
    Args:
        aggregator: TokenAggregator 实例
        
    Example:
        >>> from tableagent.trajectory import TokenAggregator
        >>> aggregator = TokenAggregator()
        >>> aggregator.add_usage({"prompt": 100, "completion": 50, "total": 150}, "gpt-4o")
        >>> print_token_statistics(aggregator)
        
        📊 Token 使用统计:
          总计:
            Prompt:     100
            Completion: 50
            Total:      150
        
          按模型分类:
            gpt-4o:
              Prompt:     100
              Completion: 50
              Total:      150
    """
    total = aggregator.get_total()
    by_model = aggregator.get_by_model()
    
    log.info(f"📊 Token 使用统计 | 总计: Prompt={total.prompt_tokens:,}, Completion={total.completion_tokens:,}, Total={total.total_tokens:,}")
    
    if by_model:
        for model, usage in by_model.items():
            log.info(f"📊 Token [{model}] | Prompt={usage.get('prompt', 0):,}, Completion={usage.get('completion', 0):,}, Total={usage.get('total', 0):,}")
