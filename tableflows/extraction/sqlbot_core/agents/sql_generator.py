"""SQL Generator Agent - 使用 tableagent 生成 SQL"""
from typing import Dict, Any
from tableagent.core.base_agent import BaseAgent
from tableagent.state import MainState


class SQLGeneratorAgent(BaseAgent):
    """SQL 生成 Agent"""

    @property
    def role_name(self) -> str:
        return "sql_generator"

    @property
    def system_prompt_template_name(self) -> str:
        return "sql_generator_system"

    @property
    def task_prompt_template_name(self) -> str:
        return "sql_generator_task"

    def build_task_prompt_variables(self, state: MainState) -> Dict[str, Any]:
        """构建任务提示词变量"""
        return {
            "question": state.get("question", ""),
            "schema_text": state.get("schema_text", ""),
            "schema_context": state.get("schema_context", {}),
            "analysis_plan": state.get("analysis_plan", {}),
        }
