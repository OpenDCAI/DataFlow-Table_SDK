"""
Extraction Runner - 统一的取数工作流执行入口
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Union

from tableagent.code_executor import safe_exec_code, exec_eval_function
from tableagent.logger import get_logger
from tableagent.trajectory import TrajectoryManager

from tableflows.extraction.utils.datasource_registry import (
    build_datasource_summary,
    normalize_datasource_specs,
    resolve_primary_datasource_id,
)
from tableflows.processing.utils.utils import extract_eval_score
from tableflows.extraction.state import ExtractionRequest, ExtractionState
from tableflows.extraction.workflow import ExtractionWorkflow

logger = get_logger(__name__)


@dataclass
class ExtractionConfig:
    model: Optional[str] = None
    score_threshold: float = 0.0
    output_mode: str = "qa"
    data_format: str = "json"
    execution_strategy: str = "core"
    output_dir: str = "./output"
    trajectory_dir: str = "./trajectories"
    sqlbot_repo_path: str = ""
    sqlbot_python_executable: str = ""
    disable_bootstrap: bool = True
    disable_learning: bool = True


@dataclass
class ExtractionResult:
    success: bool
    score: float
    output_files: List[str]
    execution_time: float
    final_answer: str = ""
    last_sql: str = ""
    sql_history: List[Dict[str, Any]] = None
    state: Optional[ExtractionState] = None
    trajectory_path: Optional[str] = None
    error: str = ""
    execution_path: str = ""

    def __repr__(self) -> str:
        return (
            f"ExtractionResult(success={self.success}, score={self.score:.3f}, files={len(self.output_files)}, "
            f"time={self.execution_time:.2f}s, path={self.execution_path or 'n/a'}, last_sql={bool(self.last_sql)})"
        )


class ExtractionRunner:
    def __init__(
        self,
        model: Optional[str] = None,
        score_threshold: float = 0.0,
        output_mode: Optional[str] = None,
        data_format: Optional[str] = None,
        execution_strategy: Optional[str] = None,
        output_dir: str = "./output",
        trajectory_dir: str = "./trajectories",
        sqlbot_repo_path: Optional[str] = None,
        sqlbot_python_executable: Optional[str] = None,
        disable_bootstrap: Optional[bool] = None,
        disable_learning: Optional[bool] = None,
    ):
        # 从 config.yaml 加载默认值
        import yaml
        extraction_config_path = Path(__file__).parent / "config.yaml"
        config_defaults = {}
        config_paths = {}
        if extraction_config_path.exists():
            try:
                with open(extraction_config_path, 'r', encoding='utf-8') as f:
                    config_data = yaml.safe_load(f)
                config_defaults = config_data.get('defaults', {})
                config_paths = config_data.get('paths', {})
            except Exception:
                pass

        self.config = ExtractionConfig(
            model=model,
            score_threshold=score_threshold,
            output_mode=output_mode or config_defaults.get('output_mode', 'qa'),
            data_format=data_format or config_defaults.get('data_format', 'json'),
            execution_strategy=execution_strategy or config_defaults.get('execution_strategy', 'core'),
            output_dir=output_dir,
            trajectory_dir=trajectory_dir,
            sqlbot_repo_path=sqlbot_repo_path or config_paths.get('sqlbot_repo_path', ''),
            sqlbot_python_executable=sqlbot_python_executable or config_paths.get('sqlbot_python_executable', ''),
            disable_bootstrap=disable_bootstrap if disable_bootstrap is not None else config_defaults.get('disable_bootstrap', True),
            disable_learning=disable_learning if disable_learning is not None else config_defaults.get('disable_learning', True),
        )
        self._workflow: Optional[ExtractionWorkflow] = None
        self._trajectory_manager: Optional[TrajectoryManager] = None

    async def run(
        self,
        task: str,
        *,
        datasource_specs: Optional[Sequence[Dict[str, Any]]] = None,
        input_files: Optional[Iterable[Union[str, Path]]] = None,
        output_mode: Optional[str] = None,
        data_format: Optional[str] = None,
        execution_strategy: Optional[str] = None,
        output_dir: Optional[str] = None,
        task_name: str = "default_extraction_task",
        selected_datasource_ids: Optional[Sequence[int]] = None,
        eval_script: Optional[Union[str, Path]] = None,
        score_rule: str = "",
    ) -> ExtractionResult:
        normalized_specs = normalize_datasource_specs(datasource_specs=datasource_specs, input_files=input_files)
        primary_datasource_id = resolve_primary_datasource_id(normalized_specs)
        selected_ids = list(selected_datasource_ids or [spec["id"] for spec in normalized_specs])

        output_dir = output_dir or self.config.output_dir
        res_path = self._prepare_output_dir(output_dir, task_name)

        # 保存时间戳用于轨迹文件命名
        from datetime import datetime
        self._run_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._task_name = task_name

        self._workflow = ExtractionWorkflow()
        self._trajectory_manager = TrajectoryManager(output_dir=self.config.trajectory_dir)

        logger.info(f"📁 数据源数量: {len(normalized_specs)}")
        logger.info(f"🎯 取数任务: {task}")

        self._trajectory_manager.start_recording(
            inputs={
                "task_objective": task,
                "datasource_count": len(normalized_specs),
                "output_mode": output_mode or self.config.output_mode,
            }
        )

        state = self._create_initial_state(
            task=task,
            res_path=res_path,
            datasource_specs=normalized_specs,
            primary_datasource_id=primary_datasource_id,
            selected_datasource_ids=selected_ids,
            output_mode=output_mode or self.config.output_mode,
            data_format=data_format or self.config.data_format,
            execution_strategy=execution_strategy or self.config.execution_strategy,
            eval_script=eval_script,
            score_rule=score_rule,
        )

        logger.info("🚀 启动 extraction 工作流...")
        workflow = self._workflow.build_workflow()
        final_state = await workflow.ainvoke(state)
        self._evaluate_outputs(final_state)

        result = self._build_result(final_state)
        result.trajectory_path = self._export_trajectory(final_state, task_name)

        logger.info(f"🏆 extraction 任务完成: {result}")
        return result

    def _prepare_output_dir(self, output_dir: str, task_name: str) -> str:
        from datetime import datetime
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        res_path = os.path.join(output_dir, f"{task_name}_{timestamp}")
        os.makedirs(res_path, exist_ok=True)
        return res_path

    def _create_initial_state(
        self,
        *,
        task: str,
        res_path: str,
        datasource_specs: List[Dict[str, Any]],
        primary_datasource_id: int,
        selected_datasource_ids: List[int],
        output_mode: str,
        data_format: str,
        execution_strategy: str,
        eval_script: Optional[Union[str, Path]],
        score_rule: str,
    ) -> ExtractionState:
        from tableagent.config import Config

        config_path = Path(__file__).parent / "config.yaml"
        _config = Config(str(config_path))

        model = self.config.model or _config.get("api.openai.model")
        api_url = _config.get("api.openai.api_url")
        api_key = _config.get("api.openai.api_key")

        request = ExtractionRequest(
            target=task,
            model=model,
            chat_api_url=api_url,
            api_key=api_key,
            datasource_specs=datasource_specs,
            output_mode=output_mode,
            data_format=data_format,
            execution_strategy=execution_strategy,
            sqlbot_repo_path=self.config.sqlbot_repo_path,
            sqlbot_python_executable=self.config.sqlbot_python_executable,
            disable_bootstrap=self.config.disable_bootstrap,
            disable_learning=self.config.disable_learning,
        )

        return ExtractionState(
            request=request,
            task_objective=task,
            datasource_specs=datasource_specs,
            datasource_summary=build_datasource_summary(datasource_specs),
            primary_datasource_id=primary_datasource_id,
            selected_datasource_ids=selected_datasource_ids,
            output_mode=output_mode,
            data_format=data_format,
            execution_strategy=execution_strategy,
            res_path=res_path,
            score_func_path=str(eval_script) if eval_script else "",
            score_rule=score_rule,
            trajectory_collector=self._trajectory_manager.collector,
        )

    def _evaluate_outputs(self, final_state: ExtractionState) -> None:
        state_get = final_state.get if hasattr(final_state, "get") else lambda key, default=None: getattr(final_state, key, default)
        output_files = list(state_get("materialized_file_paths", []) or [])
        score_func_path = state_get("score_func_path", "") or ""

        if score_func_path:
            score = exec_eval_function(score_func_path, output_files)
            final_state["execution_time"] = float(state_get("execution_time", 0.0))
        else:
            score = 1.0 if state_get("success", False) and output_files else 0.0

        final_state["score"] = score
        final_state["valid"] = score >= self.config.score_threshold
        final_state["success"] = final_state["valid"]

    def _build_result(self, final_state: ExtractionState) -> ExtractionResult:
        state_get = final_state.get if hasattr(final_state, "get") else lambda key, default=None: getattr(final_state, key, default)
        return ExtractionResult(
            success=bool(state_get("success", False)),
            score=float(state_get("score", 0.0) or 0.0),
            output_files=list(state_get("materialized_file_paths", []) or []),
            execution_time=float(state_get("execution_time", 0.0) or 0.0),
            final_answer=state_get("final_answer", "") or "",
            last_sql=state_get("last_sql", "") or "",
            sql_history=list(state_get("sql_history", []) or []),
            state=final_state,
            error=state_get("error", "") or "",
            execution_path=state_get("execution_path", "") or "",
        )

    def _export_trajectory(self, final_state: ExtractionState, task_name: str) -> Optional[str]:
        trajectory = self._trajectory_manager.stop_recording(
            state=final_state,
            workflow_name="table_extraction_workflow",
        )
        if trajectory:
            export_path = self._trajectory_manager.export(
                trajectory=trajectory,
                format="json",
                filepath=os.path.join(self.config.trajectory_dir, f"{task_name}_{self._run_timestamp}.json"),
            )
            logger.info(f"📁 extraction 轨迹已导出: {export_path}")
            return export_path
        return None


async def run(task: str, **kwargs) -> ExtractionResult:
    runner = ExtractionRunner(model=kwargs.pop("model", None))
    return await runner.run(task=task, **kwargs)
