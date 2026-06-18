import os
import asyncio
import traceback
import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Literal, Mapping
from tableagent.trajectory import TrajectoryManager, print_token_statistics
from tableagent.logger import get_logger

# 注册自定义策略（必须在创建 Agent 之前导入）
import tableflows.processing.strategy

from tableagent.graph.graph_builder import GenericGraphBuilder

from langchain_core.messages import HumanMessage, AIMessage, SystemMessage
from tableflows.processing.agent import Debugger, Decompositer, Generator, IntentUnderstanding, DataProfiling, Summarizer
from tableflows.processing.state import TableState, TableRequest
from tableflows.processing.utils.utils import retrive_operators, get_paths, extract_eval_score
from tableflows.processing.utils.data_profiling import profile_multiple_csvs
from tableflows.processing.utils.node_helpers import extract_python_code_block, write_code_file
from tableflows.processing.validators import file_sha256, validate_processing_outputs
from tableflows.processing.error_rules import retrieve_error_rules
from tableflows.processing.operator_skills import retrieve_operator_skills
from tableflows.processing.operator_runtime import build_operator_runtime_script
from tableflows.processing.claude_sdk_nodes import (
    claude_sdk_node_enabled,
    compact_node_result,
    run_claude_sdk_node,
    strict_claude_sdk_nodes_enabled,
)
from tableagent.core import get_config, set_config_path
from tableagent.core.factory import create_agent_with_config
from tableagent.utils import robust_parse_json
from tableagent.code_executor import safe_exec_code, exec_eval_function

logger = get_logger(__name__)

INTENT_REQUIRED_FIELDS = {"operation", "reason", "task_type", "suffix"}


def configured_max_debug_attempts() -> int:
    """Return the effective bounded repair budget for this process."""
    raw = os.getenv("DF_PROCESSING_MAX_DEBUG_ATTEMPTS", "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            logger.warning("Invalid DF_PROCESSING_MAX_DEBUG_ATTEMPTS=%r; using config.yaml", raw)
    return int(get_config("react.max_debug_attempts") or 0)


def _short_text(value: Any, *, limit: int = 240) -> str:
    if isinstance(value, (dict, list)):
        text = json.dumps(value, ensure_ascii=False, default=str)
    else:
        text = str(value)
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 3)] + "..."


def summarize_react_trace_deterministically(
    react_trace: Any,
    *,
    max_steps: int = 6,
    field_limit: int = 240,
) -> str:
    if not isinstance(react_trace, list) or not react_trace:
        return "ReAct trace: no recorded steps."

    lines = [f"ReAct trace: {len(react_trace)} recorded step(s)."]
    for index, step in enumerate(react_trace[:max_steps], start=1):
        if isinstance(step, dict):
            parts = []
            for key in ("thought", "action", "action_input", "observation", "answer"):
                if key in step and step[key] not in (None, ""):
                    parts.append(f"{key}={_short_text(step[key], limit=field_limit)}")
            detail = "; ".join(parts) if parts else _short_text(step, limit=field_limit)
        else:
            detail = _short_text(step, limit=field_limit)
        lines.append(f"{index}. {detail}")
    if len(react_trace) > max_steps:
        lines.append(f"... {len(react_trace) - max_steps} additional step(s) omitted.")
    return "\n".join(lines)


def _state_value(state: Mapping[str, Any] | Any, key: str, default: Any = "") -> Any:
    if isinstance(state, Mapping):
        return state.get(key, default)
    return getattr(state, key, default)


def _parse_intent_candidate(raw_result: Any) -> Any:
    if isinstance(raw_result, dict):
        for key in ("results", "answer", "output", "content"):
            value = raw_result.get(key)
            if isinstance(value, dict):
                return _parse_intent_candidate(value)
            if isinstance(value, str) and value.strip():
                parsed = _parse_intent_candidate(value)
                if isinstance(parsed, dict):
                    return parsed
        return raw_result
    if isinstance(raw_result, str):
        text = raw_result.strip()
        if not text:
            return {}
        try:
            return robust_parse_json(text, strip_double_braces=True)
        except Exception:
            return {"operation": text}
    return {}


def _infer_output_suffix(state: Mapping[str, Any] | Any) -> str:
    raw_paths = _state_value(state, "raw_table_paths", []) or []
    if isinstance(raw_paths, (str, Path)):
        raw_paths = [raw_paths]
    suffixes = [Path(str(path)).suffix.lstrip(".").lower() for path in raw_paths]
    suffixes = [suffix for suffix in suffixes if suffix]
    if suffixes:
        return suffixes[0]
    return "csv"


def normalize_intent_result(
    raw_result: Any,
    *,
    state: Mapping[str, Any] | Any,
) -> Dict[str, Any]:
    parsed = _parse_intent_candidate(raw_result)
    if not isinstance(parsed, dict):
        parsed = {}

    user_query = dict(parsed)
    missing_fields = sorted(INTENT_REQUIRED_FIELDS - set(user_query))
    task_objective = str(_state_value(state, "task_objective", "") or "")
    state_task_type = str(_state_value(state, "task_type", "") or "")

    if not user_query.get("operation"):
        user_query["operation"] = task_objective or "Process the provided table files according to the user request."
    if not user_query.get("reason"):
        user_query["reason"] = (
            "Recovered the intent contract from the public task objective and input artifacts "
            "because the intent parser output was incomplete."
        )
    if not user_query.get("task_type"):
        user_query["task_type"] = state_task_type or "TableTransformation-RowToRowTransform"
    if not user_query.get("suffix"):
        user_query["suffix"] = _infer_output_suffix(state)

    user_query["intent_contract_recovered"] = bool(missing_fields)
    if missing_fields:
        user_query["intent_contract_missing_fields"] = missing_fields
    return user_query


def public_failure_code_names(public_feedback: Dict[str, Any]) -> List[str]:
    codes = []
    for item in public_feedback.get("failure_codes", []) or []:
        if isinstance(item, dict) and item.get("code"):
            codes.append(str(item["code"]))
        elif isinstance(item, str):
            codes.append(item)
    return codes


def refresh_repair_context_from_public_feedback(
    state: TableState | Dict[str, Any],
    public_feedback: Dict[str, Any],
) -> Dict[str, Any]:
    feature_flags = (state.get("workflow_features", {}) or {}).get("features", {})
    failure_codes = public_failure_code_names(public_feedback)
    if not failure_codes:
        return {"public_failure_codes": []}

    update: Dict[str, Any] = {"public_failure_codes": failure_codes}
    task_contract = state.get("task_contract", {})
    plan_ir = state.get("plan_ir", {})
    if feature_flags.get("operator_skills", True):
        update["operator_skills"] = retrieve_operator_skills(
            task_contract=task_contract,
            plan_ir=plan_ir,
            public_failure_codes=failure_codes,
        )
    if feature_flags.get("error_rules", True):
        update["error_rules"] = retrieve_error_rules(
            task_contract=task_contract,
            plan_ir=plan_ir,
            public_failure_codes=failure_codes,
        )
    return update


def _strict_sdk_node_failure(
    state: TableState,
    node_name: str,
    reason: str,
    *,
    sdk_result: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    failure = {
        "node": node_name,
        "reason": reason,
        "fallback_blocked": True,
        "mode": "strict_claude_sdk_nodes",
    }
    update: Dict[str, Any] = {
        "strict_sdk_node_failures": [failure],
        "error_logs": [f"Strict Claude SDK node {node_name} failed: {reason}"],
    }
    if node_name == "generator":
        update["generated_codes"] = []
        update["attempts"] = state.get("attempts", 0) + 1
    if node_name == "debugger":
        update["debug_attempts"] = state.get("debug_attempts", 0) + 1
        update["debug_total_attempts"] = state.get("debug_total_attempts", 0) + 1
        update["debug_reasons"] = [failure["reason"]]
    if sdk_result is not None:
        update["claude_sdk_node_results"] = [compact_node_result(sdk_result)]
    return update


class ProcessingWorkflow:

    def __init__(
        self,
        config: Optional[Dict[str, Any]] = None,
    ):
        from pathlib import Path
        config_path = Path(__file__).parent / "config.yaml"
        set_config_path(str(config_path))
        self.api_configs = {"openai": get_config("api.openai")}
        self.trajectory_manager = TrajectoryManager(output_dir="./trajectories")

    @property
    def name(self) -> str:
        return "table_processing_workflow"

    @property
    def description(self) -> str:
        return "表格处理工作流"

    def build_workflow(self):
        """使用 GenericGraphBuilder 构建工作流"""
        
        # 创建 GenericGraphBuilder
        builder = GenericGraphBuilder(
            state_model=TableState,
            entry_point="intent_understanding"
        )
        
        logger.info("🔧 使用 GenericGraphBuilder 构建工作流")

        # ----------------------------------------------------------------------
        # TOOLS (pre_tool definitions)
        # ----------------------------------------------------------------------
        @builder.pre_tool("user_input", "intent_understanding")
        def _user_input(state: TableState):
            user_input = state['task_objective']
            return user_input
        
        @builder.pre_tool("data_profiling", "intent_understanding")
        def _data_profiling(state: TableState):
            return state.get("data_profiling", {})
        
        # ----------------------------------------------------------------------
        @builder.pre_tool("raw_table_paths", "data_profiling")
        def _raw_table_paths(state: TableState):
            return state.raw_table_paths
        
        @builder.pre_tool("operation", "data_profiling")
        def _operation(state: TableState):
            return state['user_query']['operation']
        
        @builder.pre_tool("MAX_REACT_STEPS", "data_profiling")
        def _max_react_steps(state: TableState):
            return get_config("react.max_steps")

        @builder.pre_tool("user_refine_input", "data_profiling")
        def _user_refine_input(state: TableState):
            profiling_trace_summary = state.get('profiling_trace_summary', '')
            insight = state.get('summary', '')
            return """
            Based on the previous profiling trace summary: {profiling_trace_summary},
            Based on the previous insight(about why agent don't do well): {insight}, try your best to improve the result.
            """.format(
                profiling_trace_summary=profiling_trace_summary,
                insight=insight
            )
        # ----------------------------------------------------------------------
        @builder.pre_tool('user_query', 'decompositer')
        def _user_query(state: TableState):
            return state.get('user_query', '')

        @builder.pre_tool('benchmark_task_types', 'decompositer')
        def _benchmark_task_types(state: TableState):
            from tableflows.processing.utils.constants import BENCHMARK_TASK_TYPES
            return BENCHMARK_TASK_TYPES
        # ------------------------------------------------------
        @builder.pre_tool("decomposition_result", "decomposition_codes")
        def _decomposition_result(state: TableState):
            return state.get('decomposition_result', {})
        
        @builder.pre_tool("retrieved_operators", "decomposition_codes")
        def _retrieved_operators(state: TableState):
            return state.get('retrieved_operators', [])

        # ----------------------------------------------------------------------
        @builder.pre_tool("task_meta", "generator")
        def _task_meta(state: TableState):
            return {
                "legacy_data_profiling": state.get("data_profiling", {}),
                "workbook_profile": state.get("workbook_profile", {}),
                "task_contract": state.get("task_contract", {}),
                "plan_ir": state.get("plan_ir", {}),
                "agent_runtime_contract": state.get("agent_runtime_contract", {}),
                "operator_skills": state.get("operator_skills", []),
                "error_rules": state.get("error_rules", []),
            }
        
        @builder.pre_tool("user_query", "generator")
        def _user_query(state: TableState):
            return state['user_query']
        @builder.pre_tool("user_input", "generator")
        def _user_input(state: TableState):
            user_inputs = [state['task_objective']]
            input_paths = " ".join(p.name for p in state["raw_table_paths"])
            user_inputs.append(f"输入文件的顺序与类型：{input_paths}")
            if state.get("task_contract"):
                user_inputs.append(
                    f"Task contract: {json.dumps(state.get('task_contract'), ensure_ascii=False)}"
                )
            if state.get("plan_ir"):
                user_inputs.append(
                    f"PlanIR: {json.dumps(state.get('plan_ir'), ensure_ascii=False)}"
                )
            if state.get("agent_runtime_contract"):
                user_inputs.append(
                    f"Agent runtime contract: {json.dumps(state.get('agent_runtime_contract'), ensure_ascii=False)}"
                )
            if state.get("operator_skills"):
                user_inputs.append(
                    f"Operator skills: {json.dumps(state.get('operator_skills'), ensure_ascii=False)}"
                )
            if state.get("error_rules"):
                user_inputs.append(
                    f"Public error rules: {json.dumps(state.get('error_rules'), ensure_ascii=False)}"
                )
            if state.get('debug_reasons'):
                # reasons似乎不需要压缩，除非是对整个debug历史进行总结
                user_inputs.append(
                    f"Debug Reasons:{state['debug_reasons']} You need to avoid the previous mistakes based on the summary above."
                )
            if state.get("summary"):
                    user_inputs.append(
                    f"Additional Context from previous steps: {state.get('summary')}"
                )
                    logger.info(f"Additional Context from previous steps added to generation: {state.get('summary')}")
            return user_inputs

        @builder.pre_tool("retrieved_operators", "generator")
        def _retrieved_operators(state: TableState):
            task_type = state["task_type"]
            user_query = state["user_query"]
            task_type_cate, task_type_sub_cate = task_type.split("-")
            operators_root = Path(__file__).parent / "utils" / "operators"
            operator_codes = []
            if state["use_rag"]:
                retrieved_operators = retrive_operators(state.get("operator_json_path"), task_type, user_query["operation"])
                operator_names = [op["name"] for op in retrieved_operators]
                for op_name in operator_names:
                    op_path = operators_root / task_type_cate / task_type_sub_cate / f"{op_name}.py"
                    if op_path.is_file():
                        operator_codes.append((task_type, op_path.read_text(encoding='utf-8')))
                if len(operator_codes) == 0:
                    logger.warning("RAG enabled but no operator codes found.")
            else:
                operator_names = []

            logger.info(f"GenerationStrategy: {task_type}")
            logger.info(f"Retrieved code snippets: {len(operator_codes)}")
            logger.debug(f"Retrieved operators: {operator_names}")
            operator_codes.extend(state.get('retrieved_operators', []))
            return operator_codes
    
        # ----------------------------------------------------------------------
        @builder.pre_tool("code", "debugger")
        def _code(state: TableState):
            previews_generated_codes = state.get('generated_codes', [])
            return previews_generated_codes[-1] if previews_generated_codes else ""
        
        @builder.pre_tool("error", "debugger")
        def _error(state: TableState):
            feedbacks = state.get("evaluation_feedbacks", [])
            if feedbacks and isinstance(feedbacks[-1], dict) and feedbacks[-1].get("source") == "public_validator":
                return {
                    "source": "public_validator",
                    "failure_codes": feedbacks[-1].get("failure_codes", []),
                    "warnings": feedbacks[-1].get("warnings", []),
                    "contract_checks": feedbacks[-1].get("contract_checks", {}),
                }
            error_logs = state.get('error_logs', [])
            return error_logs[-1] if error_logs else ""
        @builder.pre_tool("target", "debugger")
        def _target(state: TableState):
            return {
                "operation": state['user_query']['operation'],
                "task_contract": state.get("task_contract", {}),
                "workbook_profile": state.get("workbook_profile", {}),
                "plan_ir": state.get("plan_ir", {}),
                "agent_runtime_contract": state.get("agent_runtime_contract", {}),
                "operator_skills": state.get("operator_skills", []),
                "error_rules": state.get("error_rules", []),
            }
        
        @builder.pre_tool("input_file_paths", "debugger")
        def _input_file_paths(state: TableState):
            input_paths = " ".join(p.name for p in state["raw_table_paths"])
            return input_paths
        
        @builder.pre_tool("debug_history", "debugger")
        def _debug_history(state: TableState):
            error_logs = state['error_logs']
            return error_logs[:-1] if len(error_logs) > 1 else "No previous debug history."

        # ----------------------------------------------------------------------
        @builder.pre_tool("processed_file_paths", "summarizer")
        def _processed_file_paths(state: TableState):
            return state.get("processed_file_paths", '')
        
        @builder.pre_tool("task_objective", "summarizer")
        def _task_objective(state: TableState):
            return state.get("task_objective", '')
        
        @builder.pre_tool("raw_file_paths", "summarizer")
        def _raw_file_paths(state: TableState):
            return [str(p) for p in state["raw_table_paths"]]

        @builder.pre_tool("summarizing_trace_summary", "summarizer")
        def _summarizing_trace_summary(state: TableState):
            return state.get('summarizing_trace_summary', '')

        @builder.pre_tool("task_meta", "summarizer")
        def _task_meta(state: TableState):
            return {
                "legacy_data_profiling": state.get("data_profiling", {}),
                "workbook_profile": state.get("workbook_profile", {}),
                "task_contract": state.get("task_contract", {}),
                "plan_ir": state.get("plan_ir", {}),
                "agent_runtime_contract": state.get("agent_runtime_contract", {}),
            }
        
        @builder.pre_tool("MAX_REACT_STEPS", "summarizer")
        def _max_react_steps(state: TableState):
            return get_config("react.max_steps")
    
        
        
        # =============================================================
        # 步骤3: 创建 Agent 实例
        # =============================================================
        logger.info("📌 步骤3: 创建 Agent 实例")
        
        # 创建 Agent 实例
        intent_agent = create_agent_with_config(
            IntentUnderstanding, self.api_configs["openai"]
        )

        profiling_agent = create_agent_with_config(
            DataProfiling, self.api_configs["openai"], 
            use_custom_strategy=True,
            custom_strategy_name="llm_judge"
        )

        decomposite_agent = create_agent_with_config(
            Decompositer, self.api_configs["openai"]
        )

        generate_agent = create_agent_with_config(
            Generator, self.api_configs["openai"]
        )

        debug_agent = create_agent_with_config(
            Debugger, self.api_configs["openai"]
        )
        summarize_agent = create_agent_with_config(
            Summarizer, self.api_configs["openai"],
            use_custom_strategy=True,
            custom_strategy_name="llm_judge"
        )
        
        
        logger.info(f"✅ 已创建 Agent: {intent_agent.role_name}, {profiling_agent.role_name}, {decomposite_agent.role_name}, {generate_agent.role_name}, {debug_agent.role_name}, {summarize_agent.role_name}")
        
        # =============================================================
        # 步骤4: 添加节点（链式调用）
        # =============================================================
        logger.info("📌 步骤4: 添加节点（链式调用）")
        
        # 使用链式调用添加节点
        # 注意：Agent 对象需要包装成异步可调用函数
        async def intent_understanding_node(state: TableState) -> TableState:
            """
            示例节点 1: 使用新的策略模式创建和执行
            """
            logger.info("🔍 开始意图识别...")

            state = await intent_agent.execute(state=state)
            agent_result = state.agent_results.get(intent_agent.role_name, {})
            user_query = normalize_intent_result(agent_result, state=state)
            logger.info(f"意图识别原始输出：{user_query}")
            try:
                if not INTENT_REQUIRED_FIELDS.issubset(user_query.keys()):
                    raise ValueError("Missing required fields")
                logger.success(f"✅ 意图解析成功: {user_query}")
            except Exception as e:
                logger.error(f"❌ 意图解析失败: {e}")
                raise ValueError(f"Failed to parse user query: {e}")
            
            logger.info(f"Agent {intent_agent.role_name} 执行结果: {user_query}")
            return {"user_query": user_query, "task_type": user_query.get("task_type", "")}
        
        async def data_profiling_node(state: TableState) -> TableState:
            """
            示例节点 2: 数据分析节点
            """
            logger.info("📊 开始profiling...")
            model = state["request"]["model"]
            # 执行 agent (注意：新版 execute 不再需要 use_agent 参数)
            state = await profiling_agent.execute(state=state)
            agent_result = state.agent_results.get(profiling_agent.role_name, {})
            results = agent_result.get('results', {})
            data_profiling = results.get('answer', results)
            react_trace = results.get('react_trace', [])
            logger.info(f"Profiling 原始输出：{data_profiling}")
            profiling_trace_summary = summarize_react_trace_deterministically(react_trace)
            logger.info(f"Deterministic profiling ReAct Trace Summary:\n{profiling_trace_summary}")
            return {"profiling_trace_summary": profiling_trace_summary,
                    "data_profiling": data_profiling,
                    "execution_time": agent_result['results'].get('execution_time', 0.0),}

            # return state

        async def decompositer_node(state: TableState) -> TableState:
            logger.info("🔄 开始任务分解...")
            model = state["request"]["model"]
            # 执行 agent (注意：新版 execute 不再需要 use_agent 参数)
            state = await decomposite_agent.execute(state=state)
            agent_result = state.agent_results.get(decomposite_agent.role_name, {})
            results = agent_result.get('results', {})
            
            if "error" in results:
                logger.error(f"Decompositer 调用失败: {results['error']}")
                return {"decomposition_result": "", "retrieved_operators": []}
            
            decomposition_result = results.get('text', '')
            logger.info(f"Decompositer 原始输出：{decomposition_result}")
            operators_root = Path(__file__).parent / "utils" / "operators"
            for sub_task, task_desc in json.loads(decomposition_result).items():
                logger.info(f"子任务: {sub_task} 描述: {task_desc}")
                task_type_cate, task_type_sub_cate = sub_task.split("-")
                retrieved_operators = retrive_operators(state.get("operator_json_path"), sub_task, task_desc)
                operator_names = [op["name"] for op in retrieved_operators]
                operator_codes = []
                for op_name in operator_names:
                    op_path = operators_root / task_type_cate / task_type_sub_cate / f"{op_name}.py"
                    if op_path.is_file():
                        operator_codes.append((sub_task, op_path.read_text(encoding='utf-8')))
                if len(operator_codes) == 0:
                    logger.warning("RAG enabled but no operator codes found.")
            else:
                retrieved_operators = []
                operator_codes = []
                operator_names = []
            logger.info(f"Retrieved code snippets for decomposition: {len(operator_codes)}")
            return {"decomposition_result": decomposition_result, "retrieved_operators": operator_codes}


        async def generator_node(state: TableState) -> TableState:
            logger.info("🛠️ 开始代码生成...")
            feature_flags = (state.get("workflow_features", {}) or {}).get("features", {})
            if feature_flags.get("operator_skills", True):
                operator_plan = build_operator_runtime_script(
                    raw_paths=state.get("raw_table_paths", []),
                    task_contract=state.get("task_contract", {}),
                    workbook_profile=state.get("workbook_profile", {}),
                    plan_ir=state.get("plan_ir", {}),
                    operator_skills=state.get("operator_skills", []),
                )
                if operator_plan.selected and operator_plan.code:
                    code_path = write_code_file(state["res_path"], operator_plan.code)
                    logger.info(
                        "Public operator runtime selected; wrote deterministic script: "
                        f"{code_path}"
                    )
                    return {
                        "generated_codes": [operator_plan.code],
                        "attempts": state.get("attempts", 0) + 1,
                        "operator_runtime_results": [operator_plan.trace],
                    }
                logger.info(f"Public operator runtime declined: {operator_plan.reason}")
            if claude_sdk_node_enabled("generator"):
                strict_sdk = strict_claude_sdk_nodes_enabled()
                try:
                    sdk_result = await run_claude_sdk_node(
                        agent=generate_agent,
                        state=state,
                        node_name="generator",
                        pre_tool_results={
                            "task_meta": _task_meta(state),
                            "user_query": _user_query(state),
                            "user_input": _user_input(state),
                            "workbook_task_contract": state.get("workbook_task_contract", {}),
                            "plan_ir": state.get("plan_ir", {}),
                            "agent_runtime_contract": state.get("agent_runtime_contract", {}),
                        },
                    )
                    code = extract_python_code_block(sdk_result.get("text", ""))
                    if code:
                        code_path = write_code_file(state["res_path"], code)
                        logger.info(f"Claude SDK generator wrote code: {code_path}")
                        return {
                            "generated_codes": [code],
                            "attempts": state.get("attempts", 0) + 1,
                            "claude_sdk_node_results": [compact_node_result(sdk_result)],
                        }
                    if strict_sdk:
                        logger.error("Claude SDK generator returned no parseable code in strict mode.")
                        return _strict_sdk_node_failure(
                            state,
                            "generator",
                            "no_parseable_code",
                            sdk_result=sdk_result,
                        )
                    logger.warning("Claude SDK generator returned no parseable code; falling back to the legacy generator node.")
                except Exception as exc:
                    if strict_sdk:
                        logger.error(f"Claude SDK generator failed in strict mode: {exc}")
                        return _strict_sdk_node_failure(state, "generator", repr(exc))
                    logger.warning(f"Claude SDK generator failed; falling back to the legacy generator node: {exc}")
            state = await generate_agent.execute(state=state)
            
            results = state["agent_results"]["generator"]["results"]
            if "error" in results:
                logger.error(f"Generator 调用失败: {results['error']}")
                return {
                    "generated_codes": [],
                    "attempts": state.get("attempts", 0) + 1,
                }
            
            code = extract_python_code_block(results.get('text', ''))
            code_path = write_code_file(state["res_path"], code)

            logger.info(f"GenerationStrategy 生成代码 (尝试 {state.get('attempts', 0)+1})")
            logger.info(f"代码已写入: {code_path}")
            logger.debug(f"Generated code length: {len(code)}")
            logger.debug(f"Generated code content:\n{code}")

            return {
                "generated_codes": [code],
                "attempts": state.get("attempts", 0) + 1,
            }
        
        async def evaluator_node(state: TableState) -> TableState:
            logger.info("🧪 开始执行与评估...")
            execution_time = state['execution_time']
            script_generated_total = state.get('script_generated_total', 0) + 1
            script_runnable_total = state.get('script_runnable_total', 0)
            try:
                code_path, process_table_path = get_paths(state["res_path"])
                logger.info(f"Raw table paths: {state['raw_table_paths']}")
                input_hashes_before = {
                    str(path): file_sha256(path)
                    for path in state["raw_table_paths"]
                    if Path(path).is_file()
                }

                execution_time += safe_exec_code(
                    code_path,
                    input=[str(p) for p in state["raw_table_paths"]],
                    output_path_dir=process_table_path
                )[1]

                processed_files = [str(f) for f in Path(process_table_path).iterdir() if f.is_file()]
                feature_flags = (state.get("workflow_features", {}) or {}).get("features", {})
                if feature_flags.get("public_validators", True):
                    public_feedback = validate_processing_outputs(
                        processed_files=processed_files,
                        output_dir=process_table_path,
                        task_contract=state.get("task_contract", {}),
                        input_files=state["raw_table_paths"],
                        input_hashes_before=input_hashes_before,
                    )
                else:
                    public_feedback = {
                        "source": "public_validator_disabled",
                        "validator": "disabled_by_workflow_features",
                        "contract_checks": {},
                        "status": "skipped",
                        "valid": True,
                        "score": 1.0,
                        "reason": "public validators disabled for ablation",
                        "failure_codes": [],
                        "warnings": [],
                        "checks": [],
                    }
                public_score = float(public_feedback.get("score", 0.0))
                public_valid = bool(public_feedback.get("valid", False))
                score_func_path = state["score_func_path"]
                benchmark_reports = []
                if score_func_path:
                    try:
                        benchmark_score = exec_eval_function(score_func_path, processed_files)
                        benchmark_reports.append(
                            {
                                "source": "official_benchmark_evaluator",
                                "score": benchmark_score,
                                "status": "success",
                                "visible_to_agent": False,
                                "used_for_repair": False,
                            }
                        )
                    except Exception as eval_exc:
                        benchmark_reports.append(
                            {
                                "source": "official_benchmark_evaluator",
                                "score": 0.0,
                                "status": "error",
                                "error": repr(eval_exc),
                                "visible_to_agent": False,
                                "used_for_repair": False,
                            }
                        )
                else:
                    benchmark_reports.append(
                        {
                            "source": "public_validator_proxy",
                            "score": public_score,
                            "status": public_feedback.get("status", "unknown"),
                            "visible_to_agent": False,
                            "used_for_repair": False,
                        }
                    )
                logger.success(
                    f"Public validation valid={public_valid} score={public_score:.3f}"
                )
                script_runnable_total += 1
                repair_context_update = refresh_repair_context_from_public_feedback(state, public_feedback)
                return {
                    "messages": [AIMessage(content=f"[PublicValidator] feedback={public_feedback}")],
                    "score": public_score,
                    "valid": public_valid,
                    "evaluation_feedbacks": [public_feedback],
                    "benchmark_reports": benchmark_reports,
                    "execution_time": execution_time,
                    "script_generated_total": script_generated_total,
                    "script_runnable_total": script_runnable_total,
                    "processed_file_paths": processed_files,
                    **repair_context_update,
                }
            except Exception as e:
                tb = traceback.format_exc()
                error_msg = f"[Evaluator] 执行失败: {e}\n{tb}"
                logger.error(f"💥 执行失败 | Error: {e}")
                feedback = {"score": 0.0, "status": "error", "reason": str(e), "traceback": tb}
                return {
                    "messages": [AIMessage(content="Error:" + error_msg)],
                    "score": 0.0,
                    "valid": False,
                    "error_logs": [error_msg],
                    "evaluation_feedbacks": [feedback],
                    "execution_time": execution_time,
                    "script_generated_total": script_generated_total,
                }
            
        async def debugger_node(state: TableState) -> TableState:
            logger.info("🐞 开始调试代码...")
            if claude_sdk_node_enabled("debugger"):
                strict_sdk = strict_claude_sdk_nodes_enabled()
                try:
                    sdk_result = await run_claude_sdk_node(
                        agent=debug_agent,
                        state=state,
                        node_name="debugger",
                        pre_tool_results={
                            "task_meta": state["data_profiling"],
                            "error_logs": state.get("error_logs", []),
                            "public_validation_failures": _error(state),
                            "generated_codes": state.get("generated_codes", []),
                            "debug_reasons": state.get("debug_reasons", []),
                            "workbook_task_contract": state.get("workbook_task_contract", {}),
                            "plan_ir": state.get("plan_ir", {}),
                            "agent_runtime_contract": state.get("agent_runtime_contract", {}),
                        },
                    )
                    text = sdk_result.get("text", "").strip()
                    reason = ""
                    try:
                        parsed = robust_parse_json(text)
                        code = parsed.get("code", "")
                        reason = parsed.get("reason", "")
                    except Exception:
                        code = extract_python_code_block(text)
                        reason = "Claude SDK debugger returned a code block."
                    if code:
                        code_path = write_code_file(state["res_path"], code)
                        logger.info(f"Claude SDK debugger wrote repaired code: {code_path}")
                        return {
                            "generated_codes": [code],
                            "debug_attempts": state.get("debug_attempts", 0) + 1,
                            "debug_total_attempts": state.get("debug_total_attempts", 0) + 1,
                            "debug_reasons": [reason],
                            "claude_sdk_node_results": [compact_node_result(sdk_result)],
                        }
                    if strict_sdk:
                        logger.error("Claude SDK debugger returned no parseable code in strict mode.")
                        return _strict_sdk_node_failure(
                            state,
                            "debugger",
                            "no_parseable_code",
                            sdk_result=sdk_result,
                        )
                    logger.warning("Claude SDK debugger returned no parseable code; falling back to the legacy debugger node.")
                except Exception as exc:
                    if strict_sdk:
                        logger.error(f"Claude SDK debugger failed in strict mode: {exc}")
                        return _strict_sdk_node_failure(state, "debugger", repr(exc))
                    logger.warning(f"Claude SDK debugger failed; falling back to the legacy debugger node: {exc}")
            code = ""
            reason = ""
            last_raw = ""
            for attempt in range(configured_max_debug_attempts()):
                state = await debug_agent.execute(state=state)
                results = state["agent_results"]["debugger"]["results"]
                
                if "error" in results:
                    logger.error(f"Debugger 调用失败: {results['error']}")
                    continue
                
                last_raw = results.get('text', '').strip()
                try:
                    parsed = robust_parse_json(last_raw)
                    code = parsed.get('code', '')
                    reason = parsed.get('reason', '')
                except (json.JSONDecodeError, ValueError) as e:
                    logger.warning(f"调试 JSON 解析失败: {e}, 原始响应: {last_raw[:200]}...")
                    continue
                if code:
                    break

            if not code:
                eval_result_path = os.path.join(state["res_path"], get_config("react.eval_result_filename"))
                with open(eval_result_path, "w", encoding="utf-8") as f:
                    f.write("Score: 0.0\nValid: False\nError: Debugger 未能生成有效代码（多次失败）。\n")
                raise ValueError("Debugger 未能生成有效代码（多次失败）。")

            code_path = write_code_file(state["res_path"], code)
            logger.info(f"Debugger 生成调试后代码: {code_path}")

            return {
                "generated_codes": [code],
                "debug_attempts": state.get("debug_attempts", 0) + 1,
                "debug_total_attempts": state.get("debug_total_attempts", 0) + 1,
                "debug_reasons": [reason],
            }
        
        async def summarizer_node(state: TableState) -> TableState:
            logger.info("🔍🔍 Summarizer Node (ReAct THINK → ACTION → OBSERVE)")
            # 执行 agent (注意：新版 execute 不再需要 use_agent 参数)
            state = await summarize_agent.execute(state=state)
            agent_result = state.agent_results.get(summarize_agent.role_name, {})
            results = agent_result.get('results', {})
            summary = results.get('answer', results)
            react_trace = results.get('react_trace', [])
            summarizing_trace_summary = summarize_react_trace_deterministically(react_trace)
            logger.info(f"Deterministic summarizer ReAct Trace Summary:\n{summarizing_trace_summary}")

            logger.info(f"Summarizer 原始输出：{summary}")

            submit = isinstance(summary, str) and summary.strip().startswith("<<SUBMIT>>")
            logger.info(f"Summarizer submit={submit}")

            return {
                'summary': summary,
                'submit': submit,
                "summarizing_trace_summary": summarizing_trace_summary,
                'execution_time': agent_result['results'].get('execution_time', 0.0),
            }



        async def finalizer_node(state: TableState) -> TableState:
            logger.info("✅️ 最终结果确认，输出统计信息...")
            print_token_statistics(self.trajectory_manager.collector.token_aggregator)
            return {}

        # ------------------------------------------------------------------
        # Ⅲ. 条件边
        # ------------------------------------------------------------------
        def should_debug(state: TableState) -> Literal["debugger", "summarizer", "finalizer"]:
            """根据评分与有效性决定是否进入调试节点(最多MAX_DEBUG_ATTEMPTS次调试尝试)。"""
            debug_attemps = state.get("debug_attempts", 0)
            valid = state.get("valid", False)
            if not valid and debug_attemps < configured_max_debug_attempts():
                logger.info(f"🔄 任务未通过验证，进入调试节点（debug_attempts={debug_attemps}）")
                return "debugger"
            elif not valid and debug_attemps >= configured_max_debug_attempts():
                logger.warning(f"⚠️ 达到最大调试次数 ({debug_attemps})，强制终止（valid={valid}）")
                return "finalizer"
            else:
                logger.info("✅ 任务通过验证，进入总结节点")
                if state.get("attempts", 0) >= get_config("react.max_generate_attempts"):
                    logger.warning(f"⚠️ 达到最大重试次数 ({state.get('attempts', 0)})，强制终止")
                    return "finalizer"
                return "summarizer"


        def should_retry(state: TableState) -> Literal["data_profiling", "finalizer"]:

            attempts = state.get("attempts", 0)
            submit = state.get("submit", False)

            if attempts >= get_config("react.max_generate_attempts"):
                logger.warning(f"⚠️ 达到最大重试次数 ({attempts})，强制终止")
                return "finalizer"
            if submit:
                logger.success("🏁 Summarizer 判断任务满足要求，结束！")
                return "finalizer"
            else:
                logger.warning(f"🔄 Summarizer 发现问题，触发第 {attempts + 1} 次重试")
                return "data_profiling" 
        
        def should_decomposite(state: TableState) -> Literal["decompositer", "generator"]:
            """根据任务复杂度决定是否进入分解节点。"""
            is_dag = state.get("is_dag", {})
            if is_dag:
                logger.info("🔄 任务复杂，进入分解节点")
                return "decompositer"
            else:
                logger.info("✅ 任务简单，跳过分解节点")
                return "generator"


        # ==============================================================
        # 注册 nodes / edges
        # ==============================================================
        nodes = {
            "intent_understanding": intent_understanding_node,
            "data_profiling": data_profiling_node,
            "decompositer": decompositer_node,
            "generator": generator_node,
            'evaluator': evaluator_node,
            "summarizer": summarizer_node,
            'debugger': debugger_node,
            'finalizer': finalizer_node,
            '_end_': lambda state: state,  # 终止节点
        }


        edges = [
            ("intent_understanding", "data_profiling"),
            ("decompositer", "generator"),
            ("generator", "evaluator"),
            ("debugger", "evaluator"),
            ("finalizer", "_end_"),
        ]

        
        conditional_edges = {
            "evaluator": should_debug,
            "summarizer": should_retry,
            "data_profiling": should_decomposite,
        }
        builder.add_nodes(nodes).add_edges(edges).add_conditional_edges(conditional_edges)
        
        # =============================================================
        # 步骤6: 构建工作流
        # =============================================================
        logger.info("📌 步骤6: 构建工作流")
        
        workflow = builder.build()
        
        logger.info("✅ 工作流构建完成")
        
        return workflow

