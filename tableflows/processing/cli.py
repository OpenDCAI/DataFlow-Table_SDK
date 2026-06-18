"""
Processing CLI - 表格处理工作流命令行接口

用于批量评测和自动化测试，支持从文件系统读取任务配置并批量执行。

使用示例：
    # 运行单个任务
    python -m tableflows.processing.cli --task T0001

    # 运行多个任务
    python -m tableflows.processing.cli --tasks T0001 T0002 T0003

    # 运行任务范围
    python -m tableflows.processing.cli --task-range 1 100

    # 使用 RAG
    python -m tableflows.processing.cli --task T0001 --use_rag

    # 指定模型
    python -m tableflows.processing.cli --task T0001 --model gpt-4o
"""

import argparse
import asyncio
import datetime
import json
import os
import time
import traceback
from pathlib import Path
from typing import Any, List, Optional, Set, TYPE_CHECKING

if TYPE_CHECKING:
    from tableflows.processing.runner import ProcessingResult


class _LazyLogger:
    def __init__(self) -> None:
        self._logger: Any = None

    def _get(self) -> Any:
        if self._logger is None:
            from tableagent.logger import get_logger

            self._logger = get_logger(__name__)
        return self._logger

    def __getattr__(self, name: str) -> Any:
        return getattr(self._get(), name)


logger = _LazyLogger()


LAB_API_ENV_KEYS = ("DF_API_KEY", "QDF_API_KEY")
DISALLOWED_PERSONAL_KEY_ENV_KEYS = ("OPENAI_API_KEY", "ANTHROPIC_API_KEY")


def enforce_processing_api_guard(config: dict[str, Any]) -> dict[str, Any]:
    personal_keys = [key for key in DISALLOWED_PERSONAL_KEY_ENV_KEYS if os.getenv(key)]
    lab_keys = [key for key in LAB_API_ENV_KEYS if os.getenv(key)]
    configured_key = (
        (config.get("api", {}) or {})
        .get("openai", {})
        .get("api_key", "")
        if isinstance(config, dict)
        else ""
    )
    report = {
        "lab_api_key_env_names": lab_keys,
        "personal_key_env_names_present": personal_keys,
        "config_api_key_present": bool(configured_key),
    }
    if personal_keys:
        raise RuntimeError(
            "Refusing processing run because personal API key environment variables are present: "
            + ", ".join(personal_keys)
        )
    if not lab_keys and not configured_key:
        raise RuntimeError(
            "No lab API key configured. Set DF_API_KEY/QDF_API_KEY or provide an explicit lab api.openai.api_key."
        )
    return report


def parse_args() -> argparse.Namespace:
    """解析命令行参数"""
    parser = argparse.ArgumentParser(
        description="TableAgent Processing - 表格处理评测工具",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
示例:
  python -m tableflows.processing.cli --task T0001
  python -m tableflows.processing.cli --tasks T0001 T0002 T0003
  python -m tableflows.processing.cli --task-range 1 100 --use_rag
  python -m tableflows.processing.cli --model gpt-4o --task T0001
        """,
    )
    parser.add_argument(
        "--score-threshold", 
        type=float, 
        default=0.0,
        help="评分阈值，达到此分数视为成功 (默认: 0.0)"
    )
    parser.add_argument(
        "--task", 
        type=str, 
        help="运行单个任务，例如 T0001"
    )
    parser.add_argument(
        "--tasks", 
        nargs="+", 
        type=str, 
        help="运行多个任务，例如 --tasks T0001 T0002 T0003"
    )
    parser.add_argument(
        "--task-range", 
        nargs=2, 
        type=int, 
        metavar=("START", "END"),
        help="运行任务范围，例如 --task-range 1 100"
    )
    parser.add_argument(
        "--use-rag", 
        action="store_true", 
        default=True,
        help="启用 RAG (检索增强生成) (默认: True)"
    )
    parser.add_argument(
        "--model", 
        type=str, 
        default="gpt-4o",
        help="LLM 模型名称 (默认: gpt-4o)"
    )
    parser.add_argument(
        "--execution-strategy",
        type=str,
        default="agent",
        choices=["agent", "sdk_processing", "smoke"],
        help="Execution strategy: legacy workflow graph or pure Claude Agent SDK runtime.",
    )
    parser.add_argument(
        "--is-dag", 
        action="store_true",
        help="任务是否为 DAG 类型（需要任务分解）"
    )
    parser.add_argument(
        "--output-path", 
        type=str, 
        default="outcome",
        help="输出目录名称 (默认: outcome)"
    )
    parser.add_argument(
        "--trajectory-dir",
        type=str,
        default="./trajectories",
        help="轨迹保存目录 (默认: ./trajectories)"
    )
    parser.add_argument(
        "--input-path",
        type=str,
        default="NL2Op",
        help="输入数据类型 (默认: NL2Op)"
    )
    parser.add_argument(
        "--claude-sdk-nodes",
        type=str,
        default=os.getenv("DF_PROCESSING_CLAUDE_SDK_NODES", ""),
        help="逗号分隔的 Claude SDK 节点替换列表，例如 generator,debugger；留空关闭",
    )
    parser.add_argument(
        "--claude-sdk-node-backend",
        choices=["auto", "sdk", "openai_compatible"],
        default=os.getenv("DF_PROCESSING_CLAUDE_SDK_NODE_BACKEND", "auto"),
        help="Claude SDK 节点后端",
    )
    parser.add_argument(
        "--claude-sdk-node-max-turns",
        type=int,
        default=int(os.getenv("DF_PROCESSING_CLAUDE_SDK_NODE_MAX_TURNS", "8")),
        help="Claude SDK 节点最大 turn 数",
    )
    parser.add_argument(
        "--strict-claude-sdk-nodes",
        action="store_true",
        default=os.getenv("DF_PROCESSING_STRICT_CLAUDE_SDK_NODES", "0").strip().lower()
        in {"1", "true", "yes", "on"},
        help="Fail selected Claude SDK replacement nodes instead of falling back to legacy nodes.",
    )
    parser.add_argument(
        "--workflow-preset",
        type=str,
        default=os.getenv("DF_PROCESSING_WORKFLOW_PRESET", "trusted_full"),
        choices=[
            "agent_only",
            "agent_grounding",
            "agent_grounding_plan",
            "agent_grounding_validators",
            "trusted_full",
        ],
        help="Workflow ablation preset (default: trusted_full).",
    )
    parser.add_argument("--disable-grounding", action="store_true", help="Disable grounding contract context.")
    parser.add_argument("--disable-plan-ir", action="store_true", help="Disable PlanIR context.")
    parser.add_argument("--disable-public-validators", action="store_true", help="Disable public validator repair feedback.")
    parser.add_argument("--disable-operator-skills", action="store_true", help="Disable operator skill context.")
    parser.add_argument("--split-manifest", help="Optional split manifest JSON produced by experiment_splits.py.")
    parser.add_argument(
        "--split",
        choices=["train", "inner_validation", "outer_holdout"],
        help="Run only tasks from this split in --split-manifest.",
    )
    parser.add_argument("--fold", type=int, help="Run only tasks from this CV fold in --split-manifest.")
    parser.add_argument("--experiment-plan", help="Optional experiment plan JSON path for provenance.")
    parser.add_argument("--experiment-run-id", help="Optional experiment plan run_id for provenance.")
    return parser.parse_args()


async def run_single_task(
    task_dir: Path,
    runner: Any,
    output_root_path: str,
    operator_json_path: str,
) -> Optional["ProcessingResult"]:
    """
    执行单个评测任务
    
    Args:
        task_dir: 任务目录
        runner: ProcessingRunner 实例
        output_root_path: 输出根目录
        operator_json_path: 算子 JSON 路径
        
    Returns:
        ProcessingResult 或 None（如果任务跳过）
    """
    task_name = task_dir.name
    logger.info(f"🚀 启动任务: {task_name}")
    
    task_meta_path = task_dir / "task_meta.json"
    if not task_meta_path.exists():
        logger.warning(f"⚠️ {task_name} 缺少 task_meta.json，跳过")
        return None
    
    with open(task_meta_path, "r", encoding="utf-8") as f:
        task_data = json.load(f)
    
    user_input = task_data.get("target_en", "")
    score_rule = task_data.get("score_rule", "")
    eval_path = task_dir / "eval.py"
    
    raw_paths = list((task_dir / "raw").glob("*"))
    if not raw_paths:
        logger.warning(f"⚠️ {task_name} 没有匹配到 raw 文件，跳过")
        return None
    
    start_ts = time.perf_counter()
    try:
        result = await runner.run(
            input_files=raw_paths,
            task=user_input,
            output_dir=output_root_path,
            eval_script=eval_path,
            score_rule=score_rule,
            task_name=task_name,
            operator_json_path=operator_json_path,
        )
        return result
    except Exception as e:
        tb = traceback.format_exc()
        logger.error(f"任务 {task_name} 执行异常: {e}")
        logger.error(f"Traceback:\n{tb}")
        return None
    finally:
        elapsed = time.perf_counter() - start_ts
        readable = str(datetime.timedelta(seconds=int(elapsed)))
        logger.info(f"⏱️ 任务 {task_name} 耗时: {elapsed:.3f}s ({readable})")


def resolve_task_selection(args: argparse.Namespace) -> tuple[Optional[Set[str]], str]:
    """
    解析任务选择
    
    Returns:
        (selected_tasks, selected_tasks_str)
        - selected_tasks: 选中的任务集合，None 表示全部任务
        - selected_tasks_str: 用于日志文件名的字符串
    """
    selected_tasks: Optional[Set[str]] = None
    selected_tasks_str = ""
    
    manual_tasks: Optional[Set[str]] = None
    manual_tasks_str = ""
    if args.task:
        manual_tasks = {args.task}
        manual_tasks_str = args.task
    elif args.task_range:
        start, end = args.task_range
        if start > end:
            raise ValueError("--task-range START must be <= END")
        task_width = _task_id_width(args.input_path)
        manual_tasks = {f"T{num:0{task_width}d}" for num in range(start, end + 1)}
        manual_tasks_str = f"{start}-{end}"
    elif args.tasks:
        manual_tasks = set(args.tasks)
        manual_tasks_str = "_".join(args.tasks[:5])
        if len(args.tasks) > 5:
            manual_tasks_str += "_etc"

    split_tasks, split_tasks_str = _resolve_split_selection(args)
    if manual_tasks is not None and split_tasks is not None:
        selected_tasks = manual_tasks & split_tasks
        selected_tasks_str = f"{manual_tasks_str}_{split_tasks_str}"
    elif manual_tasks is not None:
        selected_tasks = manual_tasks
        selected_tasks_str = manual_tasks_str
    elif split_tasks is not None:
        selected_tasks = split_tasks
        selected_tasks_str = split_tasks_str
    else:
        selected_tasks_str = "all"

    return selected_tasks, selected_tasks_str


def _task_id_width(input_path: str) -> int:
    dataset_name = Path(str(input_path)).name
    return 3 if "RITBench" in dataset_name else 4


def resolve_dataset_root(
    *,
    workflow_dir: Path,
    configured_task_root_path: str,
    input_path: str,
) -> Path:
    candidate = Path(input_path).expanduser()
    if candidate.is_absolute():
        return candidate

    cwd_candidate = (Path.cwd() / candidate).resolve()
    if cwd_candidate.exists():
        return cwd_candidate

    root = Path(configured_task_root_path).expanduser()
    if not root.is_absolute():
        root = (workflow_dir / root).resolve()
    return (root / input_path).resolve()


def _resolve_split_selection(args: argparse.Namespace) -> tuple[Optional[Set[str]], str]:
    split_manifest = getattr(args, "split_manifest", None)
    split_name = getattr(args, "split", None)
    fold = getattr(args, "fold", None)
    if not split_manifest:
        if split_name or fold is not None:
            raise ValueError("--split/--fold require --split-manifest")
        return None, ""

    path = Path(split_manifest)
    data = json.loads(path.read_text(encoding="utf-8"))
    selected: set[str] = set()
    for record in data.get("records", []) or []:
        if not isinstance(record, dict) or not record.get("task_id"):
            continue
        if split_name and record.get("split") != split_name:
            continue
        if fold is not None and int(record.get("fold", -1)) != fold:
            continue
        selected.add(str(record["task_id"]))

    parts = ["split_manifest"]
    if split_name:
        parts.append(split_name)
    if fold is not None:
        parts.append(f"fold{fold}")
    return selected, "_".join(parts)


def setup_output_directory(
    args: argparse.Namespace,
    selected_tasks_str: str,
) -> str:
    """设置输出目录"""
    output_root = args.output_path
    
    if not os.path.exists("outcomes"):
        os.mkdir("outcomes")
    
    dataset_label = _slug_path_label(args.input_path)
    output_root = f"outcomes/{output_root}_{args.model}_{dataset_label}"
    if args.use_rag:
        output_root += "_rag"
    
    os.makedirs(output_root, exist_ok=True)
    return output_root


def _slug_path_label(value: str) -> str:
    label = Path(str(value)).name or str(value)
    return "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in label)


def write_aggregate_run_summary(
    output_root_path: str,
    args: argparse.Namespace,
    selected_tasks_str: str,
    results: List["ProcessingResult"],
) -> str:
    task_count = len(results)
    raw_correct_count = 0
    trusted_correct_count = 0
    agent_only_correct_count = 0
    sdk_node_count = 0
    strict_sdk_node_failure_count = 0
    hidden_fallback_count = 0
    postprocess_count = 0
    official_score_driven_repair_count = 0
    official_score_visible_count = 0
    public_validator_count = 0
    public_validator_contract_check_count = 0
    agent_runtime_contract_count = 0
    grounding_contract_count = 0
    plan_ir_count = 0
    operator_skill_count = 0
    operator_skill_task_count = 0
    error_rule_count = 0
    error_rule_task_count = 0
    public_failure_code_counts = {}
    trusted_eligible_count = 0
    agent_only_eligible_count = 0
    intent_contract_recovered_count = 0
    intent_contract_missing_field_counts = {}
    total_execution_time_sec = 0.0
    total_sdk_cost_usd = 0.0
    billed_sample_count = 0
    scores = []
    records = []

    for result in results:
        attribution = getattr(result, "attribution", {}) or {}
        raw_correct = bool(attribution.get("raw_correct_999", float(result.score or 0.0) >= 0.999))
        trusted_eligible = bool(attribution.get("trusted_eligible", False))
        agent_only_eligible = bool(attribution.get("agent_only_eligible", False))
        sdk_nodes = int(attribution.get("sdk_node_count", 0) or 0)
        strict_sdk_failures = int(attribution.get("strict_sdk_node_failure_count", 0) or 0)
        execution_time_sec = float(getattr(result, "execution_time", 0.0) or 0.0)
        sdk_cost_usd = sum(
            float(item.get("total_cost_usd") or 0.0)
            for item in attribution.get("sdk_nodes", []) or []
            if isinstance(item, dict)
        )
        has_billing = sdk_cost_usd > 0.0
        raw_correct_count += int(raw_correct)
        trusted_eligible_count += int(trusted_eligible)
        agent_only_eligible_count += int(agent_only_eligible)
        trusted_correct_count += int(raw_correct and trusted_eligible)
        agent_only_correct_count += int(raw_correct and agent_only_eligible)
        sdk_node_count += sdk_nodes
        strict_sdk_node_failure_count += strict_sdk_failures
        total_execution_time_sec += execution_time_sec
        total_sdk_cost_usd += sdk_cost_usd
        billed_sample_count += int(has_billing)
        hidden_fallback_count += int(bool(attribution.get("hidden_fallback_used", False)))
        postprocess_count += int(bool(attribution.get("postprocess_modified_output", False)))
        official_score_driven_repair_count += int(bool(attribution.get("official_score_driven_repair", False)))
        official_score_visible_count += int(bool(attribution.get("official_score_visible_to_agent_state", False)))
        public_validator_count += int(bool(attribution.get("public_validator_ran", False)))
        public_validator_contract_check_count += int(
            bool(attribution.get("public_validator_contract_checks", False))
        )
        agent_runtime_contract_count += int(bool(attribution.get("agent_runtime_contract_present", False)))
        grounding_contract_count += int(bool(attribution.get("grounding_contract_present", False)))
        intent_contract_recovered = bool(attribution.get("intent_contract_recovered", False))
        intent_contract_recovered_count += int(intent_contract_recovered)
        for field in attribution.get("intent_contract_missing_fields", []) or []:
            field_name = str(field)
            intent_contract_missing_field_counts[field_name] = (
                intent_contract_missing_field_counts.get(field_name, 0) + 1
            )
        plan_ir_count += int(bool(attribution.get("plan_ir_present", False)))
        current_operator_skill_count = int(attribution.get("operator_skill_count", 0) or 0)
        operator_skill_count += current_operator_skill_count
        operator_skill_task_count += int(current_operator_skill_count > 0)
        current_error_rule_count = int(attribution.get("error_rule_count", 0) or 0)
        error_rule_count += current_error_rule_count
        error_rule_task_count += int(current_error_rule_count > 0)
        for code in attribution.get("public_failure_codes", []) or []:
            public_failure_code_counts[code] = public_failure_code_counts.get(code, 0) + 1
        scores.append(float(result.score or 0.0))
        records.append(
            {
                "model": args.model,
                "workflow_preset": args.workflow_preset,
                "score": float(result.score or 0.0),
                "success": bool(result.success),
                "execution_time_sec": execution_time_sec,
                "sdk_cost_usd": sdk_cost_usd,
                "has_billing": has_billing,
                "raw_correct_999": raw_correct,
                "trusted_eligible": trusted_eligible,
                "agent_only_eligible": agent_only_eligible,
                "sdk_node_count": sdk_nodes,
                "strict_sdk_node_failure_count": strict_sdk_failures,
                "strict_sdk_node_failures": attribution.get("strict_sdk_node_failures", []),
                "public_validator_ran": bool(attribution.get("public_validator_ran", False)),
                "public_validator_contract_checks": bool(
                    attribution.get("public_validator_contract_checks", False)
                ),
                "grounding_contract_present": bool(
                    attribution.get("grounding_contract_present", False)
                ),
                "intent_contract_recovered": intent_contract_recovered,
                "intent_contract_missing_fields": attribution.get(
                    "intent_contract_missing_fields",
                    [],
                ),
                "plan_ir_present": bool(attribution.get("plan_ir_present", False)),
                "agent_runtime_contract_present": bool(
                    attribution.get("agent_runtime_contract_present", False)
                ),
                "operator_skill_count": current_operator_skill_count,
                "operator_skills": attribution.get("operator_skills", []),
                "error_rule_count": current_error_rule_count,
                "error_rules": attribution.get("error_rules", []),
                "official_score_visible_to_agent_state": bool(
                    attribution.get("official_score_visible_to_agent_state", False)
                ),
                "official_score_driven_repair": bool(
                    attribution.get("official_score_driven_repair", False)
                ),
                "public_failure_codes": attribution.get("public_failure_codes", []),
                "run_summary_path": getattr(result, "run_summary_path", None),
                "trajectory_path": getattr(result, "trajectory_path", None),
            }
        )

    summary = {
        "schema_version": "p0.aggregate_trusted_accuracy.v1",
        "model": args.model,
        "input_path": args.input_path,
        "selected_tasks": selected_tasks_str,
        "workflow_preset": args.workflow_preset,
        "workflow_feature_overrides": {
            "agent_runtime_contract": None,
            "grounding": False if args.disable_grounding else None,
            "plan_ir": False if args.disable_plan_ir else None,
            "public_validators": False if args.disable_public_validators else None,
            "operator_skills": False if args.disable_operator_skills else None,
        },
        "split_manifest": args.split_manifest,
        "split": args.split,
        "fold": args.fold,
        "experiment_plan": args.experiment_plan,
        "experiment_run_id": args.experiment_run_id,
        "task_count": task_count,
        "raw_correct_count": raw_correct_count,
        "raw_accuracy": raw_correct_count / task_count if task_count else 0.0,
        "trusted_eligible_count": trusted_eligible_count,
        "trusted_correct_count": trusted_correct_count,
        "trusted_accuracy": trusted_correct_count / task_count if task_count else 0.0,
        "agent_only_eligible_count": agent_only_eligible_count,
        "agent_only_correct_count": agent_only_correct_count,
        "agent_only_accuracy": agent_only_correct_count / task_count if task_count else 0.0,
        "agent_only_accuracy_on_agent_denominator": (
            agent_only_correct_count / agent_only_eligible_count
            if agent_only_eligible_count
            else 0.0
        ),
        "avg_score": sum(scores) / task_count if task_count else 0.0,
        "total_execution_time_sec": total_execution_time_sec,
        "avg_execution_time_sec": total_execution_time_sec / task_count if task_count else 0.0,
        "total_sdk_cost_usd": total_sdk_cost_usd,
        "avg_sdk_cost_usd": total_sdk_cost_usd / task_count if task_count else 0.0,
        "billed_sample_count": billed_sample_count,
        "sdk_node_count": sdk_node_count,
        "strict_sdk_node_failure_count": strict_sdk_node_failure_count,
        "hidden_fallback_count": hidden_fallback_count,
        "postprocess_count": postprocess_count,
        "official_score_driven_repair_count": official_score_driven_repair_count,
        "official_score_visible_count": official_score_visible_count,
        "public_validator_count": public_validator_count,
        "public_validator_contract_check_count": public_validator_contract_check_count,
        "agent_runtime_contract_count": agent_runtime_contract_count,
        "grounding_contract_count": grounding_contract_count,
        "intent_contract_recovered_count": intent_contract_recovered_count,
        "intent_contract_missing_field_counts": intent_contract_missing_field_counts,
        "plan_ir_count": plan_ir_count,
        "operator_skill_count": operator_skill_count,
        "operator_skill_task_count": operator_skill_task_count,
        "error_rule_count": error_rule_count,
        "error_rule_task_count": error_rule_task_count,
        "public_failure_code_counts": public_failure_code_counts,
        "records": records,
    }
    summary_path = Path(output_root_path) / "run_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return str(summary_path)


async def main_async():
    """异步主入口"""
    args = parse_args()
    from tableagent.core import load_config, set_config_path

    if args.claude_sdk_nodes:
        os.environ["DF_PROCESSING_CLAUDE_SDK_NODES"] = args.claude_sdk_nodes
        os.environ["DF_PROCESSING_CLAUDE_SDK_NODE_BACKEND"] = args.claude_sdk_node_backend
        os.environ["DF_PROCESSING_CLAUDE_SDK_NODE_MAX_TURNS"] = str(args.claude_sdk_node_max_turns)
        os.environ["DF_PROCESSING_STRICT_CLAUDE_SDK_NODES"] = "1" if args.strict_claude_sdk_nodes else "0"

    workflow_dir = Path(__file__).parent
    config_path = str(workflow_dir / "config.yaml")
    set_config_path(config_path)
    config = load_config()
    api_guard = enforce_processing_api_guard(config)
    logger.info(f"Processing API guard passed: {api_guard}")

    operator_json_path = config["paths"]["operator_json_path"]
    if not os.path.isabs(operator_json_path):
        operator_json_path = os.path.normpath(
            os.path.join(workflow_dir, operator_json_path)
        )
    
    task_root_path = resolve_dataset_root(
        workflow_dir=workflow_dir,
        configured_task_root_path=config["paths"]["task_root_path"],
        input_path=args.input_path,
    )
    
    selected_tasks, selected_tasks_str = resolve_task_selection(args)
    output_root_path = setup_output_directory(args, selected_tasks_str)

    from tableflows.processing.runner import ProcessingRunner

    runner = ProcessingRunner(
        model=args.model,
        score_threshold=args.score_threshold,
        use_rag=args.use_rag,
        is_dag=args.is_dag,
        execution_strategy=args.execution_strategy,
        output_dir=output_root_path,
        trajectory_dir=args.trajectory_dir,
        workflow_preset=args.workflow_preset,
        workflow_feature_overrides={
            "grounding": False if args.disable_grounding else None,
            "plan_ir": False if args.disable_plan_ir else None,
            "public_validators": False if args.disable_public_validators else None,
            "operator_skills": False if args.disable_operator_skills else None,
        },
        split_manifest=args.split_manifest,
        split=args.split,
        fold=args.fold,
        experiment_plan=args.experiment_plan,
        experiment_run_id=args.experiment_run_id,
    )
    
    logger.info(f"📂 任务目录: {task_root_path}")
    logger.info(f"📁 输出目录: {output_root_path}")
    logger.info(f"🎯 选中任务: {selected_tasks_str}")
    logger.info(f"Execution strategy: {args.execution_strategy}")
    if args.split_manifest:
        logger.info(
            f"🧪 Split manifest: {args.split_manifest} "
            f"(split={args.split or 'all'}, fold={args.fold if args.fold is not None else 'all'})"
        )
    logger.info(f"🤖 模型: {args.model}")
    logger.info(f"📊 RAG: {'启用' if args.use_rag else '禁用'}")
    logger.info(
        "🧩 Claude SDK nodes: "
        f"{args.claude_sdk_nodes or '关闭'} "
        f"(backend={args.claude_sdk_node_backend}, max_turns={args.claude_sdk_node_max_turns})"
    )

    results: List[ProcessingResult] = []
    
    for task_dir in task_root_path.iterdir():
        if not task_dir.is_dir():
            continue
            
        task_code = task_dir.name.split("_")[0]
        if selected_tasks is not None and task_code not in selected_tasks:
            continue
        
        result = await run_single_task(
            task_dir=task_dir,
            runner=runner,
            output_root_path=output_root_path,
            operator_json_path=operator_json_path,
        )
        if result:
            results.append(result)
    
    success_count = sum(1 for r in results if r and r.success)
    aggregate_summary_path = write_aggregate_run_summary(
        output_root_path=output_root_path,
        args=args,
        selected_tasks_str=selected_tasks_str,
        results=results,
    )
    logger.info(f"\n{'='*50}")
    logger.info(f"📊 评测完成: {success_count}/{len(results)} 任务成功")
    logger.info(f"P0 aggregate run summary: {aggregate_summary_path}")
    logger.info(f"{'='*50}")


def main():
    """CLI 入口"""
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
