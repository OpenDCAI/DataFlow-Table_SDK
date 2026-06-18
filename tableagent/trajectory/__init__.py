"""
DFA Trajectory (TRJ) - Workflow 执行轨迹导出模块

用于捕获、构建和导出 Workflow 执行过程数据，支持：
- ReAct 模式轨迹
- Workflow 模式轨迹
- 多模态数据
- Token 使用统计和成本估算
"""

from tableagent.trajectory.models import (
    TrajectoryStep,
    Trajectory,
    TrajectoryMode,
    StepRole,
    ActionType,
)
from tableagent.trajectory.collector import TrajectoryCollector
from tableagent.trajectory.builder import TrajectoryBuilder
from tableagent.trajectory.exporter import TrajectoryExporter
from tableagent.trajectory.manager import TrajectoryManager
from tableagent.trajectory.token_calculator import (
    TokenCalculator,
    TokenUsage,
    TokenAggregator,
    get_token_calculator,
    calculate_tokens,
    print_token_statistics,
)

__all__ = [
    # 数据模型
    "TrajectoryStep",
    "Trajectory",
    "TrajectoryMode",
    "StepRole",
    "ActionType",
    # 核心组件
    "TrajectoryCollector",
    "TrajectoryBuilder",
    "TrajectoryExporter",
    "TrajectoryManager",
    # Token 计算
    "TokenCalculator",
    "TokenUsage",
    "TokenAggregator",
    "get_token_calculator",
    "calculate_tokens",
    "print_token_statistics",
]
