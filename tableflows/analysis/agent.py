"""
Analysis Agent definitions.
All agents inherit from BaseAgent, register via @register decorator.
Dependency on DataAnalysisSkill declared via self.skills property.

Architecture:
    - self.skills = ["data_analysis_vis"]  (declared in each agent)
    - BaseAgent.get_post_tools() reads self.skills
    - ToolManager.register_skill() injects tools from SkillRegistry
"""

import inspect
import os
from typing import Any, Dict, List, Optional

from tableagent.core.base_agent import BaseAgent
from tableagent.core.registry import register
from tableagent.logger import get_logger

log = get_logger(__name__)


def _get_prompts_dir() -> str:
    """Get the prompts directory path relative to this file."""
    agent_file = inspect.stack()[1].filename
    agent_dir = os.path.dirname(os.path.abspath(agent_file))
    return os.path.join(agent_dir, "prompts")


# =============================================================================
# Agent Implementations
# =============================================================================


@register("insight_generator")
class InsightGenerator(BaseAgent):
    """Insight Generation Agent — recommend questions → generate code → execute → interpret."""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config, parser_type="text")

    @property
    def role_name(self) -> str:
        return "insight_generator"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_insight_generator"

    @property
    def task_prompt_template_name(self) -> str:
        return "task_prompt_for_insight_generator"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]

    @property
    def skills(self) -> List[str]:
        return ["data_analysis_vis"]


@register("crossover_agent")
class CrossoverAgent(BaseAgent):
    """Cross-annotation Agent — agents review each other's reports for cross-dataset perspectives."""

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config, parser_type="text")

    @property
    def role_name(self) -> str:
        return "crossover_agent"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_crossover"

    @property
    def task_prompt_template_name(self) -> str:
        return "task_prompt_for_crossover"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]


@register("synthesizer")
class Synthesizer(BaseAgent):
    """
    Comprehensive Synthesis Agent — integrates all reports + annotations + cross-dataset findings
    into final insights. Outputs pred_insights + pred_summary.
    """

    def __init__(self, execution_config: Optional[Dict[str, Any]] = None):
        super().__init__(execution_config=execution_config, parser_type="json")

    @property
    def role_name(self) -> str:
        return "synthesizer"

    @property
    def system_prompt_template_name(self) -> str:
        return "system_prompt_for_synthesizer"

    @property
    def task_prompt_template_name(self) -> str:
        return "task_prompt_for_synthesizer"

    @property
    def prompt_template_dirs(self) -> List[str]:
        return [_get_prompts_dir()]

    @property
    def skills(self) -> List[str]:
        return ["data_analysis_vis"]
