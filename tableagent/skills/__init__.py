"""
FlowAgent Skills 系统

提供可复用的能力包，包含工具集、提示词和执行钩子。
"""
from tableagent.skills.base import Skill
from tableagent.skills.registry import SkillRegistry, get_skill_registry
from tableagent.skills.executor import SkillExecutor

__all__ = [
    "Skill",
    "SkillRegistry",
    "get_skill_registry",
    "SkillExecutor",
]
