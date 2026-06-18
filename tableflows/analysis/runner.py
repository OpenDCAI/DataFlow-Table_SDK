"""
AnalysisRunner - High-level API for the analysis workflow.
Aligned with ProcessingRunner interface for consistency.
"""

import time
from dataclasses import dataclass, field, asdict
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from tableagent.logger import get_logger
from tableagent.trajectory import TrajectoryManager

from tableflows.analysis.state import AnalysisState, AnalysisRequest
from tableflows.analysis.workflow import AnalysisWorkflow

# Load API config from config.yaml so agents use the correct key/url
_config_path = Path(__file__).parent / "config.yaml"
if _config_path.exists():
    from tableagent.config import Config
    _yaml_config = Config(str(_config_path))
    _api_cfg = _yaml_config.get("api.openai") or {}
    _API_KEY = _api_cfg.get("api_key", "")
    _API_URL = _api_cfg.get("api_url", "")
else:
    _API_KEY = ""
    _API_URL = ""

log = get_logger(__name__)


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class AnalysisConfig:
    """Configuration for AnalysisRunner."""
    model: Optional[str] = None
    output_mode: str = "concise"
    branch_depth: int = 3
    max_questions: int = 3
    background_knowledge_pool: List[Dict[str, Any]] = field(default_factory=list)
    score_threshold: float = 0.6
    use_rag: bool = False
    output_dir: str = "./output"
    trajectory_dir: str = "./trajectories"
    operator_json_path: str = ""


@dataclass
class AnalysisResult:
    """Result of an analysis run."""
    success: bool
    pred_insights: List[str]
    pred_summary: str
    detailed_appendix: Dict[str, Any]
    execution_time: float
    attempts: int
    trajectory_path: Optional[str]
    raw_single_insights: List[Dict[str, Any]]
    raw_crossover_insights: List[Dict[str, Any]]
    output_files: List[str]


# =============================================================================
# Runner
# =============================================================================


class AnalysisRunner:

    def __init__(
        self,
        config: Optional[AnalysisConfig] = None,
        model: Optional[str] = None,
        output_mode: str = "concise",
        branch_depth: int = 3,
        max_questions: int = 3,
        background_knowledge_pool: Optional[List[Dict[str, Any]]] = None,
        score_threshold: float = 0.6,
        use_rag: bool = False,
        output_dir: str = "./output",
        trajectory_dir: str = "./trajectories",
        operator_json_path: str = "",
    ):
        """
        Initialize the runner.

        Args:
            config: Optional AnalysisConfig instance. If provided, other params are ignored.
            model: LLM model name (used if config is None).
            output_mode: Output mode (used if config is None).
            branch_depth: Max branch depth (used if config is None).
            max_questions: Max questions per branch (used if config is None).
            background_knowledge_pool: Background knowledge (used if config is None).
            score_threshold: Score threshold (used if config is None).
            use_rag: Use RAG (used if config is None).
            trajectory_dir: Trajectory output dir (used if config is None).
            operator_json_path: Operator JSON path (used if config is None).
        """
        # 从 config.yaml 加载默认值
        if config is None:
            import yaml
            analysis_config_path = Path(__file__).parent / "config.yaml"
            config_defaults = {}
            if analysis_config_path.exists():
                try:
                    with open(analysis_config_path, 'r', encoding='utf-8') as f:
                        config_data = yaml.safe_load(f)
                    config_defaults = config_data.get('analysis', {})
                except Exception:
                    pass

            # 使用 config.yaml 的默认值（如果参数未提供）
            self.config = AnalysisConfig(
                model=model,
                output_mode=output_mode or config_defaults.get('output_mode', 'concise'),
                branch_depth=branch_depth if branch_depth != 3 else config_defaults.get('branch_depth', 3),
                max_questions=max_questions if max_questions != 3 else config_defaults.get('max_questions', 3),
                background_knowledge_pool=background_knowledge_pool or [],
                score_threshold=score_threshold if score_threshold != 0.6 else config_defaults.get('score_threshold', 0.6),
                use_rag=use_rag,
                output_dir=output_dir,
                trajectory_dir=trajectory_dir,
                operator_json_path=operator_json_path,
            )
        else:
            self.config = config

        self.trajectory_manager = TrajectoryManager(
            output_dir=self.config.trajectory_dir
        )
        log.info(f"AnalysisRunner initialized with output_dir={self.config.trajectory_dir}")

    async def run(
        self,
        input_files: Optional[Union[str, List[str]]] = None,
        task: Optional[str] = None,
        datasets: Optional[Union[str, List[str]]] = None,
        global_goal: Optional[str] = None,
        output_mode: Optional[str] = None,
        background_knowledge_pool: Optional[List[Dict[str, Any]]] = None,
        output_dir: Optional[str] = None,
        task_name: Optional[str] = None,
    ) -> AnalysisResult:
        """
        Main entry point. Auto-selects single or multi-dataset mode.

        Args:
            input_files: Single file path or list of file paths (alias for datasets).
            task: The analysis objective/question (alias for global_goal).
            datasets: Single file path or list of file paths (deprecated, use input_files).
            global_goal: The analysis objective/question (deprecated, use task).
            output_mode: Override output mode ("concise" or "detailed").
            background_knowledge_pool: List of background knowledge dicts.

        Returns:
            AnalysisResult with insights, summary, and metadata.
        """
        # 参数别名处理：优先使用新参数名
        _datasets = input_files or datasets
        _task = task or global_goal

        if _datasets is None:
            raise ValueError("input_files (or datasets) is required")
        if _task is None:
            raise ValueError("task (or global_goal) is required")

        if isinstance(_datasets, str):
            _datasets = [_datasets]

        # 使用传入的参数或配置默认值
        _output_dir = output_dir or self.config.output_dir
        _trajectory_dir = self.config.trajectory_dir

        request = AnalysisRequest(
            datasets=_datasets,
            global_goal=_task,
            output_mode=output_mode or self.config.output_mode,
            background_knowledge_pool=(
                background_knowledge_pool
                or self.config.background_knowledge_pool
            ),
            use_rag=self.config.use_rag,
            branch_depth=self.config.branch_depth,
            max_questions=self.config.max_questions,
            score_threshold=self.config.score_threshold,
            model=self.config.model or "",
            trajectory_dir=_trajectory_dir,
        )

        start_time = time.time()

        # 临时覆盖 config 的 output_dir 用于此次运行
        original_output_dir = self.config.output_dir
        self.config.output_dir = _output_dir

        # Execute workflow (supports both single and multi-dataset)
        final_state = await self._execute_workflow(request)

        # 恢复原始配置
        self.config.output_dir = original_output_dir

        execution_time = time.time() - start_time

        return AnalysisResult(
            success=final_state.get("success", True),
            pred_insights=list(final_state.get("pred_insights", [])),
            pred_summary=final_state.get("pred_summary", ""),
            detailed_appendix=final_state.get("detailed_appendix", {}),
            execution_time=execution_time,
            attempts=final_state.get("attempts", 0),
            trajectory_path=final_state.get("trajectory_path"),
            raw_single_insights=list(final_state.get("raw_single_insights", [])),
            raw_crossover_insights=list(final_state.get("raw_crossover_insights", [])),
            output_files=list(final_state.get("output_files", [])),
        )

    async def _execute_workflow(self, request: AnalysisRequest) -> Dict[str, Any]:
        """
        Internal method: Execute analysis workflow.
        Supports both single and multi-dataset analysis.
        """
        log.info(f"Running analysis workflow: {len(request.datasets)} dataset(s)")

        wf = AnalysisWorkflow(config={
            "output_dir": self.config.output_dir,
            "trajectory_dir": request.trajectory_dir
        })
        workflow = wf.build_workflow()

        # Apply API credentials from config.yaml to the request so agents use them
        request.api_key = _API_KEY
        request.chat_api_url = _API_URL

        initial_state = AnalysisState(
            request=request,
            global_goal=request.global_goal,
            output_mode=request.output_mode,
            model=request.model,
            use_rag=request.use_rag,
            branch_depth=request.branch_depth,
            max_questions=request.max_questions,
            score_threshold=request.score_threshold,
            background_knowledge_pool=request.background_knowledge_pool,
        )

        final_state = await workflow.ainvoke(asdict(initial_state))
        return final_state


# =============================================================================
# Convenience function
# =============================================================================


async def run(
    datasets: Union[str, List[str]],
    global_goal: str,
    **kwargs,
) -> AnalysisResult:
    """
    Convenience function aligned with ProcessingRunner.run() interface.

    Usage:
        result = await run("data.csv", "分析销售趋势")
    """
    runner = AnalysisRunner()
    return await runner.run(datasets, global_goal, **kwargs)
