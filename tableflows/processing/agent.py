"""
Table Processing Agent 定义

定义表格处理工作流所需的多个 Agent：
- IntentUnderstanding: 意图理解
- DataProfiling: 数据画像
- Decompositer: 任务分解
- Generator: 代码生成
- Debugger: 代码调试
- Summarizer: 结果总结
"""
import os
import inspect
from typing import Any, Dict, List, Optional

from tableagent.core.base_agent import BaseAgent
from tableagent.core.registry import register
from tableagent.tools.manager import get_tool_manager
from tableagent.logger import get_logger

log = get_logger(__name__)


def _get_prompts_dir() -> str:
    """获取 prompts 目录路径"""
    agent_file = inspect.stack()[1].filename
    agent_dir = os.path.dirname(os.path.abspath(agent_file))
    return os.path.join(agent_dir, "prompts")


@register("debugger")
class Debugger(BaseAgent):
    """代码调试 Agent - 分析和修复代码错误"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config, parser_type='text')
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "debugger"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_debugger"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]


@register("decompositer")
class Decompositer(BaseAgent):
    """任务分解 Agent - 将复杂任务分解为子任务"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config, parser_type='text')
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "decompositer"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_decompositer"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]


@register("generator")
class Generator(BaseAgent):
    """代码生成 Agent - 根据任务生成处理代码"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config, parser_type='text')
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "generator"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_generator"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]


@register("intent_understanding")
class IntentUnderstanding(BaseAgent):
    """意图理解 Agent - 解析用户输入并识别任务类型"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config)
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "intent_understanding"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_intent_understanding"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]

    def get_task_prompt_params(self, pre_tool_results: Dict[str, Any]) -> Dict[str, Any]:
        return {
            'user_input': pre_tool_results.get('user_input', []),
            'task_meta': pre_tool_results.get('data_profiling', {}),
        }


@register("data_profiling")
class DataProfiling(BaseAgent):
    """数据画像 Agent - 分析数据特征和统计信息"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config)
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "data_profiling"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_data_profiling"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]


@register("summarizer")
class Summarizer(BaseAgent):
    """结果总结 Agent - 总结处理结果和经验"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config)
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "summarizer"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_summarizer"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]
