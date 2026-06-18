"""
Extraction workflow agents.
"""

import inspect
import os
from typing import Any, Dict, List, Optional

from tableagent.core.base_agent import BaseAgent
from tableagent.core.registry import register
from tableagent.tools.manager import get_tool_manager


def _get_prompts_dir() -> str:
    agent_file = inspect.stack()[1].filename
    agent_dir = os.path.dirname(os.path.abspath(agent_file))
    return os.path.join(agent_dir, "prompts")


@register("extraction_intent_understanding")
class ExtractionIntentUnderstanding(BaseAgent):
    """识别取数请求的输出模式和返回格式。"""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config)
        if self.tool_manager is None:
            self.tool_manager = get_tool_manager()

    @property
    def role_name(self) -> str:
        return "extraction_intent_understanding"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_extraction_intent_understanding"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]

    def get_task_prompt_params(self, pre_tool_results: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "user_input": pre_tool_results.get("user_input", ""),
            "datasource_summary": pre_tool_results.get("datasource_summary", ""),
            "requested_output_mode": pre_tool_results.get("requested_output_mode", "qa"),
            "requested_data_format": pre_tool_results.get("requested_data_format", "json"),
        }
