import json
import re
import tempfile
from typing import Dict, Any

from pathlib import Path
from langchain_core.messages import AIMessage, HumanMessage

from tableagent.strategies import ExecutionStrategy
from tableagent.strategies import StrategyFactory
from tableagent.core import (
    truncate_for_log,
    observation_to_message,
)
from tableagent.config import Config
from tableagent.code_executor import safe_exec_code
from tableagent.state import MainState
from tableagent.logger import get_logger

from tableagent.llm.text import extract_token_usage_from_response
from tableagent.trajectory.token_calculator import TokenCalculator

log = get_logger(__name__)


class LLMJudgeStrategy(ExecutionStrategy):

    def __init__(self, agent, config):
        self.agent = agent
        self.config = config
        self.model = config.model_name if hasattr(config, 'model_name') else config
        # 加载配置对象
        config_path = Path(__file__).parent / "config.yaml"
        self._config = Config(str(config_path))
        # 同步 ReAct 循环步数：以 config.yaml 中的 max_steps 为准
        self.agent.react_max_retries = self._config.get("react.max_steps")

    async def execute(self, state: MainState, **kwargs) -> Dict[str, Any]:
        log.info(f"[TableStrategy] 执行 {self.agent.role_name}，表格处理模式")
        
        # 执行前置工具获取结果
        pre_tool_results = await self.agent.execute_pre_tools(state)
        
        # 执行表格处理模式
        return await self.process_table_mode(state, pre_tool_results)
        
    async def process_table_mode(self, state: MainState, pre_tool_results: Dict[str, Any]) -> Dict[str, Any]:
        """
        ReAct_Table 模式处理 - 基于 ReAct 框架的表格处理

        循环调用 LLM，执行 THINK → ACTION → OBSERVE 的模式，直到获得最终结果或达到最大步骤限制。

        Args:
            state (MainState): 当前状态对象
            pre_tool_results (Dict[str, Any]): 前置工具执行结果

        Returns:
            Dict[str, Any]: 包含数据分析结果或错误信息的字典
        """
        log.info("🔍🔍 开始 ReAct_Table 模式处理")
        messages = self.agent.build_messages(state, pre_tool_results)
        react_trace = []
        execution_time = state.get('execution_time', 0.0)
        for step in range(1, self.agent.react_max_retries + 1):
            log.info(f"➡️ ReAct Step {step}/{self.agent.react_max_retries}")
            llm = self.agent.create_llm(state, bind_post_tools=False)
            response = await llm.ainvoke(messages)

            token_usage = extract_token_usage_from_response(response)
            if token_usage:
                log.info(f"Token 使用: {token_usage}")
            if hasattr(state, 'trajectory_collector') and state.trajectory_collector:
                state.trajectory_collector.on_llm_call(
                    model=self.model,
                    messages=[{"role": msg.type, "content": msg.content} for msg in messages],
                    response=response,
                    token_usage=token_usage,
                    temperature=self.agent.temperature
                )

            raw_output = response.content.strip()
            log.debug(f"Raw LLM Output:\n{raw_output}")

            messages.append(AIMessage(content=raw_output))

            # 使用配置对象读取标签模式
            think_pattern = self._config.get("react.think_tag_pattern")
            answer_pattern = self._config.get("react.answer_tag_pattern")
            action_pattern = self._config.get("react.action_tag_pattern")

            thinks = re.findall(think_pattern, raw_output, re.DOTALL | re.IGNORECASE)
            thinks = [t.strip() for t in thinks if t.strip()]

            answer_obj = None
            answer_match = re.search(answer_pattern, raw_output, re.DOTALL)
            if answer_match:
                ans_raw = answer_match.group(1)
                try:
                    answer_obj = json.loads(ans_raw)
                except Exception:
                    answer_obj = ans_raw.strip()

            code = None
            action_match = re.search(action_pattern, raw_output, re.DOTALL | re.IGNORECASE)
            if action_match and answer_obj is None:
                act_raw = action_match.group(1)
                code_match = re.search(r"```(?:python)?\s*(.*?)\s*```", act_raw, re.DOTALL)
                if code_match:
                    code = code_match.group(1).strip()
                else:
                    code = act_raw.strip()

            for tb in thinks:
                react_trace.append({"step": len(react_trace) + 1, "type": "think", "content": tb})
                log.info(f"💭 THINK: {tb}")

            if answer_obj is not None:
                answer = answer_obj
                log.info("🎯 最终答案已生成！")
                break
            if not code:
                obs = {"status": "error", "stderr": "未解析到 ACTION 或 ANSWER."}
            else:
                log.debug(f"🔧 执行代码 ({len(code)} chars)")
                log.debug(f"Code Content:\n{code}")
                with tempfile.TemporaryDirectory() as tmp_dir:
                    script_path = Path(tmp_dir) / "react_step.py"
                    script_path.write_text(code, encoding="utf-8")
                    try:
                        stdout, exec_time = safe_exec_code(
                            py_path=script_path,
                            input=[str(p) for p in state["raw_table_paths"]],
                            output_path_dir=str(Path(tmp_dir) / "output")
                        )
                        execution_time += exec_time
                        obs = {"status": "success", "stdout": stdout, "exec_time_sec": round(exec_time, 2)}
                    except Exception as e:
                        obs = {"status": "error", "stderr": str(e)}
                        log.error(f"💥 代码执行失败: {e}")

            react_trace.append({"step": len(react_trace) + 1, "type": "observation", "content": json.dumps(obs, ensure_ascii=False)})
            status_icon = "✅" if obs.get("status") == "success" else "❌"
            log.info(f"{status_icon} OBS: {truncate_for_log(obs.get('stdout', obs.get('stderr', '')))}")

            messages.append(HumanMessage(content=observation_to_message(obs) + "你的代码必须是完全自包含的，可以独立执行。不要依赖之前的上下文或代码片段。"))

        else:
            answer = {"error": "max_steps_reached"}

        return {
            "answer": answer,
            "react_trace": react_trace,
            "execution_time": execution_time,
        }


StrategyFactory.register("llm_judge", LLMJudgeStrategy)
log.info("✓ LLMJudgeStrategy 已自动注册")

if __name__ == "__main__":
    from tableagent.strategies import StrategyFactory
    log.info(f"已注册的策略: {list(StrategyFactory._strategies.keys())}")
