"""
Processing Runner - 表格处理工作流的统一执行入口

提供简洁的 API 供外部调用，封装了工作流的初始化、执行和结果返回。

配置优先级：
    1. ProcessingRunner 参数（最高优先级）
    2. config.yaml 默认值

使用示例：
    from tableflows.processing import ProcessingRunner

    # 方式1: 使用默认配置（从 config.yaml 读取）
    runner = ProcessingRunner()
    result = await runner.run(
        input_files=["data.csv"],
        task="Fill missing values in the age column",
    )

    # 方式2: 使用自定义配置
    runner = ProcessingRunner(
        model="gpt-4o-mini",
        score_threshold=0.8,
        use_rag=False,
    )
    result = await runner.run(
        input_files=["data.csv"],
        task="Remove duplicate rows",
    )
"""

import hashlib
import json
import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

from tableagent.logger import get_logger
from tableagent.core import get_config
from tableagent.trajectory import TrajectoryManager

from tableflows.processing.state import TableState, TableRequest
from tableflows.processing.workflow import ProcessingWorkflow, configured_max_debug_attempts
from tableflows.processing.artifact_diff import build_artifact_diff
from tableflows.processing.grounding import build_workbook_task_contract
from tableflows.processing.plan_ir import build_plan_ir
from tableflows.processing.agent_runtime_contract import build_agent_runtime_contract
from tableflows.processing.operator_skills import retrieve_operator_skills
from tableflows.processing.error_rules import retrieve_error_rules
from tableflows.processing.workflow_features import load_workflow_features
from tableflows.processing.utils.data_profiling import profile_multiple_csvs

logger = get_logger(__name__)


def _dedupe_sdk_node_results(results: Any) -> List[dict]:
    if not isinstance(results, list):
        return []
    unique: List[dict] = []
    seen = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        key = (
            item.get("node"),
            item.get("backend"),
            item.get("runtime_stage"),
            item.get("runtime_schema_version"),
            item.get("ok"),
            item.get("duration_sec"),
            item.get("model"),
            item.get("error"),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    return unique


@dataclass
class ProcessingConfig:
    """
    表格处理运行时配置
    
    仅包含运行时可覆盖的参数，其他配置（API 密钥、路径等）从 config.yaml 读取。
    
    Attributes:
        model: LLM 模型名称（None 时使用 config.yaml 默认值）
        score_threshold: 评分阈值，达到此分数视为成功
        use_rag: 是否使用 RAG 检索增强
        is_dag: 是否为 DAG 任务（需要任务分解）
        output_dir: 输出目录
        trajectory_dir: 轨迹保存目录
    """
    model: Optional[str] = None
    score_threshold: float = 0.0
    use_rag: bool = True
    is_dag: bool = False
    execution_strategy: str = "agent"
    output_dir: str = "./output"
    trajectory_dir: str = "./trajectories"
    workflow_preset: str = "trusted_full"
    workflow_feature_overrides: Dict[str, Optional[bool]] = field(default_factory=dict)
    split_manifest: Optional[str] = None
    split: Optional[str] = None
    fold: Optional[int] = None
    experiment_plan: Optional[str] = None
    experiment_run_id: Optional[str] = None


@dataclass
class ProcessingResult:
    """
    表格处理结果
    
    Attributes:
        success: 是否成功
        score: 最终评分
        output_files: 输出文件路径列表
        execution_time: 执行时间（秒）
        attempts: 尝试次数
        state: 最终状态对象
        trajectory_path: 轨迹文件路径
    """
    success: bool
    score: float
    output_files: List[str]
    execution_time: float
    attempts: int
    state: Optional[TableState] = None
    trajectory_path: Optional[str] = None
    run_summary_path: Optional[str] = None
    attribution: Dict[str, Any] = field(default_factory=dict)
    
    def __repr__(self) -> str:
        return (
            f"ProcessingResult(success={self.success}, score={self.score:.3f}, "
            f"attempts={self.attempts}, time={self.execution_time:.2f}s)"
        )


class ProcessingRunner:
    """
    表格处理工作流执行器
    
    提供简洁的 API 来执行表格处理任务。
    
    配置优先级：
        1. 构造函数参数（最高）
        2. config.yaml 默认值
    
    Example:
        >>> runner = ProcessingRunner(model="gpt-4o")
        >>> result = await runner.run(
        ...     input_files=["sales.csv"],
        ...     task="Remove duplicate entries",
        ... )
        >>> print(f"Score: {result.score}, Success: {result.success}")
    """
    
    def __init__(
        self,
        model: Optional[str] = None,
        score_threshold: float = 0.0,
        use_rag: bool = True,
        is_dag: bool = False,
        execution_strategy: str = "agent",
        output_dir: str = "./output",
        trajectory_dir: str = "./trajectories",
        operator_json_path: Optional[str] = None,
        workflow_preset: str = "trusted_full",
        workflow_feature_overrides: Optional[Dict[str, Optional[bool]]] = None,
        split_manifest: Optional[str] = None,
        split: Optional[str] = None,
        fold: Optional[int] = None,
        experiment_plan: Optional[str] = None,
        experiment_run_id: Optional[str] = None,
    ):
        """
        初始化执行器

        Args:
            model: LLM 模型名称（None 使用 config.yaml 默认值）
            score_threshold: 评分阈值
            use_rag: 是否使用 RAG
            is_dag: 是否为 DAG 任务
            output_dir: 输出目录
            trajectory_dir: 轨迹目录
            operator_json_path: 算子库路径（None 使用 config.yaml 默认值）
        """
        # 从 config.yaml 加载默认 operator_json_path
        if operator_json_path is None and use_rag:
            try:
                import yaml
                processing_config_path = Path(__file__).parent / "config.yaml"
                if processing_config_path.exists():
                    with open(processing_config_path, 'r', encoding='utf-8') as f:
                        config_data = yaml.safe_load(f)
                    default_path = config_data.get('paths', {}).get('operator_json_path', '')
                    if default_path:
                        operator_json_path = str(Path(__file__).parent / default_path)
            except Exception:
                pass

        self.config = ProcessingConfig(
            model=model,
            score_threshold=score_threshold,
            use_rag=use_rag,
            is_dag=is_dag,
            execution_strategy=execution_strategy,
            output_dir=output_dir,
            trajectory_dir=trajectory_dir,
            workflow_preset=workflow_preset,
            workflow_feature_overrides=workflow_feature_overrides or {},
            split_manifest=split_manifest,
            split=split,
            fold=fold,
            experiment_plan=experiment_plan,
            experiment_run_id=experiment_run_id,
        )
        self.operator_json_path = operator_json_path or ""

        self._workflow: Optional[ProcessingWorkflow] = None
        self._trajectory_manager: Optional[TrajectoryManager] = None
        
    @classmethod
    def from_config(cls, config: ProcessingConfig) -> "ProcessingRunner":
        """
        从配置对象创建执行器
        
        Args:
            config: 配置对象
            
        Returns:
            ProcessingRunner 实例
        """
        return cls(
            model=config.model,
            score_threshold=config.score_threshold,
            use_rag=config.use_rag,
            is_dag=config.is_dag,
            execution_strategy=config.execution_strategy,
            output_dir=config.output_dir,
            trajectory_dir=config.trajectory_dir,
            workflow_preset=config.workflow_preset,
            workflow_feature_overrides=config.workflow_feature_overrides,
            split_manifest=config.split_manifest,
            split=config.split,
            fold=config.fold,
            experiment_plan=config.experiment_plan,
            experiment_run_id=config.experiment_run_id,
        )
    
    async def run(
        self,
        input_files: Union[str, Path, List[Union[str, Path]]],
        task: str,
        output_dir: Optional[str] = None,
        eval_script: Optional[Union[str, Path]] = None,
        score_rule: str = "",
        task_name: str = "default_task",
        task_type: str = "DataImputation",
        operator_json_path: Optional[str] = None,
    ) -> ProcessingResult:
        """
        执行表格处理任务
        
        Args:
            input_files: 输入文件路径（单个或多个）
            task: 任务描述
            output_dir: 输出目录（覆盖配置）
            eval_script: 评估脚本路径
            score_rule: 评分规则描述
            task_name: 任务名称
            task_type: 任务类型
            operator_json_path: 算子 JSON 路径
            
        Returns:
            ProcessingResult 处理结果
        """
        output_dir = output_dir or self.config.output_dir

        raw_paths = self._normalize_input_files(input_files)
        res_path = self._prepare_output_dir(output_dir, task_name)

        # 保存时间戳用于轨迹文件命名
        from datetime import datetime
        self._run_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self._task_name = task_name

        self._workflow = ProcessingWorkflow()
        self._trajectory_manager = TrajectoryManager(output_dir=self.config.trajectory_dir)
        
        logger.info(f"📁 输入文件: {[str(p) for p in raw_paths]}")
        logger.info(f"🎯 任务: {task}")
        
        data_profiling = self._run_data_profiling(raw_paths, res_path)
        workflow_features = load_workflow_features(
            preset=self.config.workflow_preset,
            overrides=self.config.workflow_feature_overrides,
        )
        feature_flags = workflow_features.get("features", {})
        if feature_flags.get("grounding", True):
            workbook_task_contract = build_workbook_task_contract(
                task=task,
                raw_paths=raw_paths,
                data_profiling=data_profiling,
                score_rule=score_rule,
            )
        else:
            workbook_task_contract = {}
        plan_ir = (
            build_plan_ir(workbook_task_contract.get("task_contract", {}))
            if feature_flags.get("plan_ir", True)
            else {}
        )
        operator_skills = (
            retrieve_operator_skills(
                task_contract=workbook_task_contract.get("task_contract", {}),
                plan_ir=plan_ir,
            )
            if feature_flags.get("operator_skills", True)
            else []
        )
        error_rules = (
            retrieve_error_rules(
                task_contract=workbook_task_contract.get("task_contract", {}),
                plan_ir=plan_ir,
            )
            if feature_flags.get("operator_skills", True)
            else []
        )
        agent_runtime_contract = (
            build_agent_runtime_contract(
                task_contract=workbook_task_contract.get("task_contract", {}),
                plan_ir=plan_ir,
                workflow_features=workflow_features,
            )
            if feature_flags.get("agent_runtime_contract", True)
            else {}
        )

        self._trajectory_manager.start_recording(
            inputs={"task_objective": task, "task_type": task_type}
        )

        state = self._create_initial_state(
            raw_paths=raw_paths,
            task=task,
            res_path=res_path,
            eval_path=eval_script,
            score_rule=score_rule,
            task_name=task_name,
            task_type=task_type,
            operator_json_path=operator_json_path or self.operator_json_path,
            data_profiling=data_profiling,
            workbook_task_contract=workbook_task_contract,
            plan_ir=plan_ir,
            agent_runtime_contract=agent_runtime_contract,
            operator_skills=operator_skills,
            error_rules=error_rules,
            workflow_features=workflow_features,
        )

        if self.config.execution_strategy == "sdk_processing":
            from tableflows.processing.sdk_runtime import run_sdk_processing_workflow

            logger.info("Starting Claude Agent SDK processing runtime...")
            final_state = await run_sdk_processing_workflow(state)
        elif self.config.execution_strategy == "smoke":
            raise ValueError(
                "processing smoke fallback is disabled in the P0 clean baseline; "
                "use execution_strategy='agent'."
            )
        else:
            logger.info("🚀 启动工作流...")
            workflow = self._workflow.build_workflow()
            final_state = await workflow.ainvoke(state)
        
        result = self._build_result(final_state, task_name)

        trajectory_path = self._export_trajectory(final_state, task_name)
        result.trajectory_path = trajectory_path
        result.run_summary_path = self._export_run_summary(
            final_state=final_state,
            result=result,
            task_name=task_name,
            raw_paths=raw_paths,
            eval_path=eval_script,
            trajectory_path=trajectory_path,
        )
        
        logger.info(f"🏆 任务完成: {result}")
        
        return result
    
    def _normalize_input_files(
        self, input_files: Union[str, Path, List[Union[str, Path]]]
    ) -> List[Path]:
        """标准化输入文件路径"""
        if isinstance(input_files, (str, Path)):
            input_files = [input_files]
        return [Path(f) for f in input_files]
    
    def _prepare_output_dir(self, output_dir: str, task_name: str) -> str:
        """准备输出目录"""
        from datetime import datetime
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        res_path = os.path.join(output_dir, f"{task_name}_{timestamp}")
        os.makedirs(res_path, exist_ok=True)
        return res_path
    
    def _run_data_profiling(
        self, raw_paths: List[Path], res_path: str
    ) -> Dict[str, Any]:
        """执行数据画像"""
        logger.info("🔍 执行数据画像...")
        profiling = profile_multiple_csvs(raw_paths, res_path)
        if "error" in profiling.values():
            logger.warning("数据画像部分失败")
        return profiling

    def _create_initial_state(
        self,
        raw_paths: List[Path],
        task: str,
        res_path: str,
        eval_path: Optional[Union[str, Path]],
        score_rule: str,
        task_name: str,
        task_type: str,
        operator_json_path: Optional[str],
        data_profiling: Dict[str, Any],
        workbook_task_contract: Dict[str, Any],
        plan_ir: Dict[str, Any],
        agent_runtime_contract: Dict[str, Any],
        operator_skills: List[dict],
        error_rules: List[dict],
        workflow_features: Dict[str, Any],
    ) -> TableState:
        """创建初始状态"""
        from tableagent.core import get_config
        
        model = self.config.model or get_config("api.openai.model")
        
        return TableState(
            request=TableRequest(target=task, model=model),
            task_objective=task,
            score_threshold=self.config.score_threshold,
            task_type=task_type,
            res_path=res_path,
            data_profiling=data_profiling,
            workbook_profile=workbook_task_contract.get("workbook_profile", {}),
            task_contract=workbook_task_contract.get("task_contract", {}),
            workbook_task_contract=workbook_task_contract,
            plan_ir=plan_ir,
            agent_runtime_contract=agent_runtime_contract,
            operator_skills=operator_skills,
            error_rules=error_rules,
            workflow_features=workflow_features,
            raw_table_paths=raw_paths,
            score_func_path=str(eval_path) if eval_path else "",
            gt_table_path="",
            profiling_trace_summary="",
            summarizing_trace_summary="",
            score=-1,
            valid=True,
            attempts=0,
            use_rag=self.config.use_rag,
            is_dag=self.config.is_dag,
            error_logs=[],
            execution_time=0.0,
            score_rule=score_rule,
            debug_attempts=0,
            model=model,
            task_name=task_name,
            operator_json_path=operator_json_path or "",
            current_best_score_and_code=(0.0, ""),
            trajectory_collector=self._trajectory_manager.collector,
        )
    
    def _build_result(
        self, final_state: TableState, task_name: str
    ) -> ProcessingResult:
        """构建结果对象"""
        score = self._benchmark_score(final_state)
        processed_files = final_state.get("processed_file_paths", [])

        return ProcessingResult(
            success=final_state.get("submit", False),
            score=score,
            output_files=processed_files,
            execution_time=final_state.get("execution_time", 0.0),
            attempts=final_state.get("attempts", 0),
            state=final_state,
        )

    def _benchmark_score(self, final_state: TableState) -> float:
        reports = final_state.get("benchmark_reports", []) or []
        for report in reversed(reports):
            if not isinstance(report, dict) or report.get("status") != "success":
                continue
            try:
                return float(report.get("score", 0.0) or 0.0)
            except Exception:
                continue
        return float(final_state.get("score", 0.0) or 0.0)

    def _repo_root(self) -> Path:
        return Path(__file__).resolve().parents[2]

    def _git_metadata(self) -> Dict[str, Any]:
        repo_root = self._repo_root()
        metadata: Dict[str, Any] = {"commit": None, "dirty": None}
        try:
            commit = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=repo_root,
                text=True,
                capture_output=True,
                check=True,
            ).stdout.strip()
            status = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=repo_root,
                text=True,
                capture_output=True,
                check=True,
            ).stdout
            metadata.update(
                {
                    "commit": commit,
                    "dirty": bool(status.strip()),
                    "status_porcelain": status,
                    "status_porcelain_sha256": hashlib.sha256(status.encode("utf-8")).hexdigest(),
                }
            )
        except Exception as exc:
            metadata["error"] = str(exc)
        return metadata

    def _file_hashes(self, paths: List[Union[str, Path]]) -> Dict[str, str]:
        hashes: Dict[str, str] = {}
        for item in paths or []:
            path = Path(item)
            if not path.is_file():
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
            hashes[str(path)] = digest.hexdigest()
        return hashes

    def _build_attribution(self, final_state: TableState, result: ProcessingResult) -> Dict[str, Any]:
        sdk_results = _dedupe_sdk_node_results(final_state.get("claude_sdk_node_results", []) or [])
        sdk_processing_artifacts = final_state.get("sdk_processing_artifacts", {}) or {}
        sdk_processing_used = bool(sdk_processing_artifacts)
        operator_runtime_results = [
            item
            for item in (final_state.get("operator_runtime_results", []) or [])
            if isinstance(item, dict)
        ]
        operator_runtime_used = any(bool(item.get("selected", False)) for item in operator_runtime_results)
        strict_sdk_failures = final_state.get("strict_sdk_node_failures", []) or []
        benchmark_reports = final_state.get("benchmark_reports", []) or []
        public_feedbacks = final_state.get("evaluation_feedbacks", []) or []
        score = float(result.score or 0.0)
        threshold = float(final_state.get("score_threshold", self.config.score_threshold) or 0.0)
        debug_attempts = int(final_state.get("debug_attempts", 0) or 0)
        max_repair_attempts = configured_max_debug_attempts()
        task_contract = final_state.get("task_contract", {}) or {}
        repair_policy = task_contract.get("repair_policy", {}) if isinstance(task_contract, dict) else {}
        official_evaluator_ran = any(
            isinstance(report, dict)
            and report.get("source") == "official_benchmark_evaluator"
            for report in benchmark_reports
        )
        official_score_visible = any(
            isinstance(report, dict) and bool(report.get("visible_to_agent", False))
            for report in benchmark_reports
        )
        official_score_driven_repair = any(
            isinstance(report, dict) and bool(report.get("used_for_repair", False))
            for report in benchmark_reports
        ) or (official_score_visible and debug_attempts > 0)
        public_validator_ran = any(
            isinstance(feedback, dict) and feedback.get("source") == "public_validator"
            for feedback in public_feedbacks
        )
        public_validator_contract_checks = any(
            isinstance(feedback, dict)
            and feedback.get("source") == "public_validator"
            and bool(feedback.get("contract_checks", {}))
            for feedback in public_feedbacks
        )
        public_validator_check_names = sorted(
            {
                check_name
                for feedback in public_feedbacks
                if isinstance(feedback, dict) and isinstance(feedback.get("contract_checks"), dict)
                for check_name, enabled in feedback["contract_checks"].items()
                if enabled
            }
        )
        public_failure_codes = sorted(
            {
                failure.get("code")
                for feedback in public_feedbacks
                if isinstance(feedback, dict)
                for failure in feedback.get("failure_codes", []) or []
                if isinstance(failure, dict) and failure.get("code")
            }
        )
        runtime_error_repair_signal = any(
            isinstance(item, str) and item.strip()
            for item in final_state.get("error_logs", []) or []
        )
        public_repair_signal_present = bool(public_failure_codes) or runtime_error_repair_signal
        bounded_repair_policy_satisfied = (
            bool(repair_policy.get("bounded_repair", True))
            and bool(repair_policy.get("may_use_public_validation_feedback", True))
            and bool(repair_policy.get("must_not_use_official_benchmark_score", True))
            and debug_attempts <= max_repair_attempts
            and not official_score_driven_repair
        )
        sdk_recovered_after_error = any(
            isinstance(item, dict) and bool(item.get("recovered_after_error", False))
            for item in sdk_results
        )
        grounding_contract_present = bool(final_state.get("workbook_task_contract", {}))
        plan_ir_present = bool(final_state.get("plan_ir", {}))
        agent_runtime_contract = final_state.get("agent_runtime_contract", {}) or {}
        runtime_contract_present = bool(agent_runtime_contract)
        operator_skills = final_state.get("operator_skills", []) or []
        error_rules = self._merge_error_rules(
            final_state.get("error_rules", []) or [],
            retrieve_error_rules(
                task_contract=final_state.get("task_contract", {}) or {},
                plan_ir=final_state.get("plan_ir", {}) or {},
                public_failure_codes=public_failure_codes,
            ),
        )
        hidden_fallback_used = self.config.execution_strategy == "smoke"
        postprocess_modified_output = False
        task_specific_patch_used = False
        forbidden_artifact_used = False
        user_query = final_state.get("user_query", {}) or {}
        intent_contract_recovered = (
            isinstance(user_query, dict)
            and bool(user_query.get("intent_contract_recovered", False))
        )
        intent_contract_missing_fields = (
            user_query.get("intent_contract_missing_fields", [])
            if isinstance(user_query, dict)
            else []
        )

        return {
            "raw_correct_999": score >= 0.999,
            "passed_config_threshold": score >= threshold,
            "trusted_eligible": not any(
                [
                    hidden_fallback_used,
                    postprocess_modified_output,
                    task_specific_patch_used,
                    forbidden_artifact_used,
                    official_score_driven_repair,
                ]
            ),
            "agent_only_eligible": (len(sdk_results) > 0 or sdk_processing_used)
            and not sdk_recovered_after_error
            and not operator_runtime_used,
            "sdk_node_count": len(sdk_results),
            "sdk_processing_route_used": sdk_processing_used,
            "sdk_processing_model": sdk_processing_artifacts.get("model"),
            "sdk_processing_tool_call_count": int(sdk_processing_artifacts.get("tool_call_count", 0) or 0),
            "sdk_processing_num_turns": int(sdk_processing_artifacts.get("num_turns", 0) or 0),
            "sdk_processing_cost_usd": float(sdk_processing_artifacts.get("total_cost_usd", 0.0) or 0.0),
            "operator_runtime_used": operator_runtime_used,
            "operator_runtime_count": len(
                [item for item in operator_runtime_results if bool(item.get("selected", False))]
            ),
            "operator_runtime_results": operator_runtime_results,
            "strict_sdk_node_failure_count": len(strict_sdk_failures),
            "strict_sdk_node_failures": [
                {
                    "node": item.get("node"),
                    "reason": item.get("reason"),
                    "fallback_blocked": item.get("fallback_blocked"),
                    "mode": item.get("mode"),
                }
                for item in strict_sdk_failures
                if isinstance(item, dict)
            ],
            "sdk_nodes": [
                {
                    "node": item.get("node"),
                    "backend": item.get("backend"),
                    "runtime_stage": item.get("runtime_stage"),
                    "runtime_schema_version": item.get("runtime_schema_version"),
                    "ok": item.get("ok"),
                    "duration_sec": item.get("duration_sec"),
                    "recovered_after_error": item.get("recovered_after_error"),
                    "total_cost_usd": item.get("total_cost_usd"),
                }
                for item in sdk_results
                if isinstance(item, dict)
            ],
            "sdk_processing_artifacts": sdk_processing_artifacts,
            "contribution_sources": {
                "sdk_agent": len(sdk_results) > 0 or sdk_processing_used,
                "legacy_node": not sdk_processing_used and len(sdk_results) == 0 and not strict_sdk_failures and not operator_runtime_used,
                "public_validator": public_validator_ran,
                "operator_or_skill": bool(
                    final_state.get("retrieved_operators", [])
                    or operator_skills
                    or operator_runtime_used
                ),
                "operator_runtime": operator_runtime_used,
                "operator_skills": bool(operator_skills),
                "error_rules": bool(error_rules),
                "grounding_contract": grounding_contract_present,
                "intent_contract_recovery": intent_contract_recovered,
                "plan_ir": plan_ir_present,
                "agent_runtime_contract": runtime_contract_present,
                "postprocess": postprocess_modified_output,
                "benchmark_reporter": official_evaluator_ran,
                "human_review": False,
            },
            "hidden_fallback_used": hidden_fallback_used,
            "postprocess_modified_output": postprocess_modified_output,
            "task_specific_patch_used": task_specific_patch_used,
            "forbidden_artifact_used": forbidden_artifact_used,
            "official_evaluator_ran": official_evaluator_ran,
            "official_score_driven_repair": official_score_driven_repair,
            "official_score_visible_to_agent_state": official_score_visible,
            "public_validator_ran": public_validator_ran,
            "public_validator_contract_checks": public_validator_contract_checks,
            "public_validator_check_names": public_validator_check_names,
            "public_failure_codes": public_failure_codes,
            "repair_policy": {
                "may_use_public_validation_feedback": bool(
                    repair_policy.get("may_use_public_validation_feedback", True)
                ),
                "must_not_use_official_benchmark_score": bool(
                    repair_policy.get("must_not_use_official_benchmark_score", True)
                ),
                "bounded_repair": bool(repair_policy.get("bounded_repair", True)),
            },
            "repair_attempt_count": debug_attempts,
            "max_repair_attempts": max_repair_attempts,
            "public_repair_signal_present": public_repair_signal_present,
            "runtime_error_repair_signal": runtime_error_repair_signal,
            "bounded_repair_policy_satisfied": bounded_repair_policy_satisfied,
            "grounding_contract_present": grounding_contract_present,
            "intent_contract_recovered": intent_contract_recovered,
            "intent_contract_missing_fields": sorted(
                str(field) for field in intent_contract_missing_fields or []
            ),
            "plan_ir_present": plan_ir_present,
            "agent_runtime_contract_present": runtime_contract_present,
            "agent_runtime_stage_sequence": agent_runtime_contract.get("stage_sequence", []),
            "operator_skill_count": len(operator_skills),
            "operator_skills": [
                {
                    "name": item.get("name"),
                    "capability": item.get("capability"),
                    "source": item.get("source"),
                    "match_score": item.get("match_score"),
                    "matched_failure_codes": item.get("matched_failure_codes", []),
                }
                for item in operator_skills
                if isinstance(item, dict)
            ],
            "error_rule_count": len(error_rules),
            "error_rules": [
                {
                    "name": item.get("name"),
                    "capability": item.get("capability"),
                    "source": item.get("source"),
                    "match_score": item.get("match_score"),
                    "matched_failure_codes": item.get("matched_failure_codes", []),
                    "public_contract_only": item.get("public_contract_only", False),
                }
                for item in error_rules
                if isinstance(item, dict)
            ],
        }

    def _merge_error_rules(self, *groups: List[dict]) -> List[dict]:
        by_name: Dict[str, dict] = {}
        for group in groups:
            for item in group or []:
                if not isinstance(item, dict):
                    continue
                name = str(item.get("name") or "")
                if not name:
                    continue
                existing = by_name.get(name)
                if existing is None or int(item.get("match_score", 0) or 0) > int(
                    existing.get("match_score", 0) or 0
                ):
                    by_name[name] = item
                elif existing is not None:
                    merged_failures = sorted(
                        {
                            *[str(code) for code in existing.get("matched_failure_codes", []) or []],
                            *[str(code) for code in item.get("matched_failure_codes", []) or []],
                        }
                    )
                    existing["matched_failure_codes"] = merged_failures
        return [by_name[name] for name in sorted(by_name)]

    def _export_run_summary(
        self,
        final_state: TableState,
        result: ProcessingResult,
        task_name: str,
        raw_paths: List[Path],
        eval_path: Optional[Union[str, Path]],
        trajectory_path: Optional[str],
    ) -> str:
        attribution = self._build_attribution(final_state, result)
        result.attribution = attribution
        processed_files = result.output_files or []
        config_path = Path(__file__).parent / "config.yaml"
        workflow_features = final_state.get("workflow_features", {}) or {}
        experiment_plan_path = Path(self.config.experiment_plan) if self.config.experiment_plan else None
        split_manifest_path = Path(self.config.split_manifest) if self.config.split_manifest else None
        summary = {
            "schema_version": "p0.trusted_attribution.v1",
            "task_name": task_name,
            "model": self.config.model,
            "score": float(result.score or 0.0),
            "public_score": float(final_state.get("score", 0.0) or 0.0),
            "success": bool(result.success),
            "attempts": int(result.attempts or 0),
            "execution_time_sec": float(result.execution_time or 0.0),
            "workflow_config": {
                "execution_strategy": self.config.execution_strategy,
                "use_rag": self.config.use_rag,
                "is_dag": self.config.is_dag,
                "score_threshold": self.config.score_threshold,
                "workflow_preset": self.config.workflow_preset,
                "workflow_feature_overrides": self.config.workflow_feature_overrides,
                "claude_sdk_nodes": os.getenv("DF_PROCESSING_CLAUDE_SDK_NODES", ""),
                "strict_claude_sdk_nodes": os.getenv(
                    "DF_PROCESSING_STRICT_CLAUDE_SDK_NODES",
                    "0",
                ).strip().lower() in {"1", "true", "yes", "on"},
                "config_path": str(config_path),
                "config_sha256": self._file_hashes([config_path]).get(str(config_path)),
                "workflow_variants_path": workflow_features.get("source"),
                "workflow_variants_sha256": workflow_features.get("source_sha256"),
                "split_manifest": self.config.split_manifest,
                "split_manifest_sha256": self._file_hashes([split_manifest_path]).get(str(split_manifest_path))
                if split_manifest_path
                else None,
                "split": self.config.split,
                "fold": self.config.fold,
                "experiment_plan": self.config.experiment_plan,
                "experiment_plan_sha256": self._file_hashes([experiment_plan_path]).get(str(experiment_plan_path))
                if experiment_plan_path
                else None,
                "experiment_run_id": self.config.experiment_run_id,
            },
            "workflow_features": workflow_features,
            "git": self._git_metadata(),
            "input_files": [str(path) for path in raw_paths],
            "input_hashes": self._file_hashes(raw_paths),
            "workbook_task_contract": final_state.get("workbook_task_contract", {}) or {},
            "plan_ir": final_state.get("plan_ir", {}) or {},
            "agent_runtime_contract": final_state.get("agent_runtime_contract", {}) or {},
            "operator_skills": final_state.get("operator_skills", []) or [],
            "operator_runtime_results": final_state.get("operator_runtime_results", []) or [],
            "eval_script": str(eval_path) if eval_path else "",
            "artifact_hashes": self._file_hashes(processed_files),
            "output_files": processed_files,
            "artifact_diff": build_artifact_diff(
                input_files=raw_paths,
                output_files=processed_files,
            ),
            "benchmark_reports": final_state.get("benchmark_reports", []) or [],
            "trajectory_path": trajectory_path,
            "trajectory_sha256": self._file_hashes([trajectory_path]).get(str(trajectory_path))
            if trajectory_path
            else None,
            "attribution": attribution,
            "failure_distribution": [
                feedback.get("status", "unknown")
                for feedback in (final_state.get("evaluation_feedbacks", []) or [])
                if isinstance(feedback, dict)
            ],
        }
        summary_path = Path(final_state.get("res_path", self.config.output_dir)) / "run_summary.json"
        summary_path.write_text(
            json.dumps(summary, indent=2, ensure_ascii=False, default=str),
            encoding="utf-8",
        )
        logger.info(f"P0 run summary exported: {summary_path}")
        return str(summary_path)

    def _export_trajectory(self, final_state: TableState, task_name: str) -> Optional[str]:
        """导出执行轨迹"""
        trajectory = self._trajectory_manager.stop_recording(
            state=final_state,
            workflow_name="table_processing_workflow"
        )
        
        if trajectory:
            export_path = self._trajectory_manager.export(
                trajectory=trajectory,
                format="json",
                filepath=os.path.join(self.config.trajectory_dir, f"{task_name}_{self._run_timestamp}.json")
            )
            logger.info(f"📁 轨迹已导出: {export_path}")
            return export_path
        return None


async def run(
    input_files: Union[str, Path, List[Union[str, Path]]],
    task: str,
    model: Optional[str] = None,
    **kwargs,
) -> ProcessingResult:
    """
    便捷函数：快速执行表格处理任务
    
    Args:
        input_files: 输入文件路径
        task: 任务描述
        model: 模型名称（None 使用 config.yaml 默认值）
        **kwargs: 其他参数传递给 ProcessingRunner.run()
        
    Returns:
        ProcessingResult 处理结果
        
    Example:
        >>> result = await run(
        ...     input_files=["data.csv"],
        ...     task="Fill missing values",
        ...     model="gpt-4o",
        ... )
    """
    runner = ProcessingRunner(model=model)
    return await runner.run(input_files=input_files, task=task, **kwargs)
