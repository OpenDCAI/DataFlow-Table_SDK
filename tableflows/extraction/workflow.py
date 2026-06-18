from __future__ import annotations

import csv
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, Literal, Optional

from tableagent.config import Config
from tableagent.core.factory import create_agent_with_config
from tableagent.graph.graph_builder import GenericGraphBuilder
from tableagent.logger import get_logger
from tableagent.trajectory import TrajectoryManager

from tableflows.extraction.agent import ExtractionIntentUnderstanding
from tableflows.extraction.utils.native_engine import run_native_extraction
from tableflows.extraction.utils.sqlbot_bridge import SqlBotBridge, SqlBotBridgeConfig
from tableflows.extraction.sqlbot_core import InternalSQLBotAgent
from tableflows.extraction.utils.sqlbot_inprocess import SqlBotInProcessAdapter, SqlBotInProcessConfig
from tableflows.extraction.utils.smart_engine import run_smart_extraction
from tableflows.extraction.utils.smoke_engine import run_smoke_extraction
from tableflows.extraction.state import ExtractionState

logger = get_logger(__name__)


def _default_sqlbot_repo_path() -> Path:
    return Path(__file__).resolve().parents[3] / "langgraph_sqlbot"


def _default_sqlbot_python() -> str:
    candidate = Path("D:/Anaconda3/envs/sqlbot/python.exe")
    if candidate.exists():
        return str(candidate)
    return ""


class ExtractionWorkflow:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        config_path = Path(__file__).parent / "config.yaml"
        self._config = Config(str(config_path))
        self.api_configs = {"openai": self._config.get("api.openai")}
        self.trajectory_manager = TrajectoryManager(output_dir="./trajectories")

    @property
    def name(self) -> str:
        return "table_extraction_workflow"

    @property
    def description(self) -> str:
        return "结构化取数工作流"

    def _resolve_sqlbot_paths(self, state: ExtractionState) -> tuple[str, str]:
        repo_path = (
            state.request.sqlbot_repo_path
            or os.getenv("TABLEFLOW_SQLBOT_REPO", "").strip()
            or self._config.get("paths.sqlbot_repo_path")
            or str(_default_sqlbot_repo_path())
        )
        python_executable = (
            state.request.sqlbot_python_executable
            or os.getenv("TABLEFLOW_SQLBOT_PYTHON", "").strip()
            or self._config.get("paths.sqlbot_python_executable")
            or _default_sqlbot_python()
        )
        return repo_path, python_executable

    def _build_bridge(self, state: ExtractionState) -> SqlBotBridge:
        repo_path, python_executable = self._resolve_sqlbot_paths(state)

        bridge_config = SqlBotBridgeConfig(
            repo_path=repo_path,
            python_executable=python_executable,
            model=state.request.model,
            api_base=state.request.chat_api_url,
            api_key=state.request.api_key,
            disable_bootstrap=state.request.disable_bootstrap,
            disable_learning=state.request.disable_learning,
            timeout_seconds=float(os.getenv("TABLEFLOW_SQLBOT_TIMEOUT", "30")),
        )
        return SqlBotBridge(bridge_config)

    def _build_inprocess_adapter(self, state: ExtractionState) -> SqlBotInProcessAdapter:
        repo_path, _ = self._resolve_sqlbot_paths(state)

        adapter_config = SqlBotInProcessConfig(
            repo_path=repo_path,
            model=state.request.model,
            api_base=state.request.chat_api_url,
            api_key=state.request.api_key,
            disable_bootstrap=state.request.disable_bootstrap,
            disable_learning=state.request.disable_learning,
            timeout_seconds=float(os.getenv("TABLEFLOW_SQLBOT_TIMEOUT", "30")),
        )
        return SqlBotInProcessAdapter(adapter_config)

    def build_workflow(self):
        builder = GenericGraphBuilder(
            state_model=ExtractionState,
            entry_point="intent_understanding",
        )

        logger.info("🔧 使用 GenericGraphBuilder 构建 extraction 工作流")

        extraction_role = "extraction_intent_understanding"

        @builder.pre_tool("user_input", extraction_role)
        def _user_input(state: ExtractionState):
            return state.task_objective

        @builder.pre_tool("datasource_summary", extraction_role)
        def _datasource_summary(state: ExtractionState):
            return state.datasource_summary

        @builder.pre_tool("requested_output_mode", extraction_role)
        def _requested_output_mode(state: ExtractionState):
            return state.output_mode

        @builder.pre_tool("requested_data_format", extraction_role)
        def _requested_data_format(state: ExtractionState):
            return state.data_format

        intent_agent = create_agent_with_config(
            ExtractionIntentUnderstanding,
            self.api_configs["openai"],
        )

        def _run_local_smoke(state: ExtractionState) -> Dict[str, Any]:
            logger.info("🧪 使用本地 smoke 引擎执行 extraction")
            start_ts = time.perf_counter()
            smoke_result = run_smoke_extraction(
                question=state.task_objective,
                datasource_specs=state.datasource_specs,
                output_mode=state.output_mode,
                data_format=state.data_format,
            )
            elapsed = time.perf_counter() - start_ts
            return {
                "success": bool(smoke_result.get("success", False)),
                "final_answer": smoke_result.get("final_answer", "") or "",
                "summary": smoke_result.get("final_answer", "") or "",
                "sql_history": smoke_result.get("sql_history", []) or [],
                "last_sql": smoke_result.get("last_sql", "") or "",
                "query_result_data": smoke_result.get("query_result_data"),
                "export_data": smoke_result.get("export_data"),
                "error": smoke_result.get("error", "") or "",
                "error_logs": [msg for msg in [smoke_result.get("error")] if msg],
                "bridge_metadata": {"fallback": "smoke"},
                "execution_path": "smoke",
                "execution_time": state.execution_time + elapsed,
            }

        def _run_local_native(state: ExtractionState) -> Dict[str, Any]:
            logger.info("🧠 使用本地 native 引擎执行 extraction")
            start_ts = time.perf_counter()
            native_result = run_native_extraction(
                question=state.task_objective,
                datasource_specs=state.datasource_specs,
                output_mode=state.output_mode,
                data_format=state.data_format,
            )
            elapsed = time.perf_counter() - start_ts
            return {
                "success": bool(native_result.get("success", False)),
                "final_answer": native_result.get("final_answer", "") or "",
                "summary": native_result.get("final_answer", "") or "",
                "sql_history": native_result.get("sql_history", []) or [],
                "last_sql": native_result.get("last_sql", "") or "",
                "query_result_data": native_result.get("query_result_data"),
                "export_data": native_result.get("export_data"),
                "error": native_result.get("error", "") or "",
                "error_logs": [msg for msg in [native_result.get("error")] if msg],
                "bridge_metadata": {"fallback": "native"},
                "execution_path": "native",
                "execution_time": state.execution_time + elapsed,
            }

        async def _run_internal_core(state: ExtractionState) -> Dict[str, Any]:
            logger.info("🧩 使用仓库内 sqlbot_core 执行 extraction")
            start_ts = time.perf_counter()
            agent = InternalSQLBotAgent(
                model=state.request.model,
                api_base=state.request.chat_api_url,
                api_key=state.request.api_key,
            )
            result = await agent.run(
                question=state.task_objective,
                datasource_specs=state.datasource_specs,
                output_mode=state.output_mode,
                data_format=state.data_format,
            )
            elapsed = time.perf_counter() - start_ts
            sql_history = result.get("sql_history", []) or []
            execution_path = "core"
            if sql_history:
                source = str(sql_history[0].get("source", "") or "")
                if "fallback_native" in source or source.endswith("_native"):
                    execution_path = "core_fallback_native"
            return {
                "success": bool(result.get("success", False)),
                "final_answer": result.get("final_answer", "") or "",
                "summary": result.get("final_answer", "") or "",
                "sql_history": sql_history,
                "last_sql": result.get("last_sql", "") or "",
                "query_result_data": result.get("query_result_data"),
                "export_data": result.get("export_data"),
                "error": result.get("error", "") or "",
                "error_logs": [msg for msg in [result.get("error")] if msg],
                "bridge_metadata": {"fallback": "sqlbot_core"},
                "execution_path": execution_path,
                "execution_time": state.execution_time + elapsed,
            }

        async def intent_understanding_node(state: ExtractionState) -> ExtractionState:
            logger.info("🔍 开始 extraction 意图识别...")

            explicit_output_mode = state.output_mode
            explicit_data_format = state.data_format
            explicit_execution_strategy = state.execution_strategy

            if explicit_output_mode and explicit_data_format and explicit_execution_strategy:
                logger.info("🪄 extraction 请求已显式指定输出模式，跳过额外意图识别")
                return {
                    "output_mode": explicit_output_mode,
                    "data_format": explicit_data_format,
                    "execution_strategy": explicit_execution_strategy,
                    "intent_reason": "Used runner-provided extraction execution hints.",
                }

            state = await intent_agent.execute(state=state)
            agent_result = state.agent_results.get(intent_agent.role_name, {})
            result = agent_result.get("results", {}) or {}

            output_mode = result.get("output_mode") or explicit_output_mode or self._config.get("defaults.output_mode")
            data_format = result.get("data_format") or explicit_data_format or self._config.get("defaults.data_format")
            execution_strategy = (
                result.get("execution_strategy")
                or state.execution_strategy
                or self._config.get("defaults.execution_strategy")
            )

            return {
                "output_mode": output_mode,
                "data_format": data_format,
                "execution_strategy": execution_strategy,
                "intent_reason": result.get("reason", ""),
            }

        async def sqlbot_execute_node(state: ExtractionState) -> ExtractionState:
            execution_strategy = (state.execution_strategy or "").lower()
            supported_native_types = {"csv", "sqlite"}
            datasource_types = {
                str(spec.get("type", "")).lower()
                for spec in (state.datasource_specs or [])
            }

            if execution_strategy == "smoke":
                return _run_local_smoke(state)
            if execution_strategy == "native":
                return _run_local_native(state)
            if execution_strategy == "smart":
                logger.info("✨ smart 策略已收敛到 sqlbot_core（兼容入口）")
                return await _run_internal_core(state)
            if execution_strategy == "core":
                logger.info("🧩 core 策略命中仓库内 sqlbot_core 主路径")
                return await _run_internal_core(state)
            if execution_strategy == "auto" and datasource_types and datasource_types.issubset(supported_native_types):
                logger.info("🧭 auto 策略优先命中本地 sqlbot_core")
                try:
                    return await _run_internal_core(state)
                except Exception:
                    return _run_local_native(state)

            logger.info("🚀 legacy/ega 策略触发，开始调用外部 SQLBot agent...")
            start_ts = time.perf_counter()
            try:
                adapter = self._build_inprocess_adapter(state)
                bridge_result = await adapter.run(
                    question=state.task_objective,
                    datasource_specs=state.datasource_specs,
                    primary_datasource_id=state.primary_datasource_id,
                    selected_datasource_ids=state.selected_datasource_ids,
                    output_mode=state.output_mode,
                    data_format=state.data_format,
                    execution_strategy=state.execution_strategy,
                )
            except Exception as exc:
                elapsed = time.perf_counter() - start_ts
                inprocess_error = str(exc)
                should_fallback_to_local = (
                    len(state.datasource_specs) == 1
                    and str(state.datasource_specs[0].get("type", "")).lower() in {"csv", "sqlite"}
                )
                should_skip_subprocess = (
                    should_fallback_to_local
                    or "502" in inprocess_error
                    or "timed out" in inprocess_error.lower()
                    or "timeout" in inprocess_error.lower()
                )
                if should_skip_subprocess:
                    logger.warning("⚠️ in-process SQLBot 已明确失败，跳过 subprocess bridge")
                    bridge_error = f"inprocess: {inprocess_error}"
                    if should_fallback_to_local:
                        try:
                            local_state = _run_local_native(state)
                            local_kind = "native"
                        except Exception:
                            local_state = _run_local_smoke(state)
                            local_kind = "smoke"
                        local_elapsed = max(
                            float(local_state.get("execution_time", 0.0)) - float(state.execution_time or 0.0),
                            0.0,
                        )
                        local_state["bridge_metadata"] = {
                            "fallback": f"{local_kind}_after_inprocess_exception",
                            "bridge_error": bridge_error,
                        }
                        local_state["execution_time"] = float(state.execution_time or 0.0) + elapsed + local_elapsed
                        return local_state
                    return {
                        "success": False,
                        "error": bridge_error,
                        "error_logs": [bridge_error],
                        "execution_time": state.execution_time + elapsed,
                    }
                logger.warning("⚠️ in-process SQLBot 调用失败，尝试 subprocess bridge")
                try:
                    bridge = self._build_bridge(state)
                    bridge_result = await bridge.run(
                        question=state.task_objective,
                        datasource_specs=state.datasource_specs,
                        primary_datasource_id=state.primary_datasource_id,
                        selected_datasource_ids=state.selected_datasource_ids,
                        output_mode=state.output_mode,
                        data_format=state.data_format,
                        execution_strategy=state.execution_strategy,
                    )
                except Exception as bridge_exc:
                    bridge_error = f"inprocess: {inprocess_error} | subprocess: {bridge_exc}"
                    should_fallback_to_local = (
                        len(state.datasource_specs) == 1
                        and str(state.datasource_specs[0].get("type", "")).lower() in {"csv", "sqlite"}
                    )
                    if should_fallback_to_local:
                        logger.warning("⚠️ SQLBot agent 不可用，自动回退到本地 native/smoke 引擎")
                        try:
                            local_state = _run_local_native(state)
                            local_kind = "native"
                        except Exception:
                            local_state = _run_local_smoke(state)
                            local_kind = "smoke"
                        local_elapsed = max(
                            float(local_state.get("execution_time", 0.0)) - float(state.execution_time or 0.0),
                            0.0,
                        )
                        local_state["bridge_metadata"] = {
                            "fallback": f"{local_kind}_after_agent_exception",
                            "bridge_error": bridge_error,
                        }
                        local_state["execution_time"] = float(state.execution_time or 0.0) + elapsed + local_elapsed
                        return local_state
                    return {
                        "success": False,
                        "error": bridge_error,
                        "error_logs": [bridge_error],
                        "execution_time": state.execution_time + elapsed,
                    }
            elapsed = time.perf_counter() - start_ts

            result = bridge_result.get("result", {}) or {}
            bridge_error = result.get("error", "") or bridge_result.get("error", "") or ""
            should_fallback_to_local = (
                bridge_error
                and "502" in bridge_error
                and len(state.datasource_specs) == 1
                and str(state.datasource_specs[0].get("type", "")).lower() in {"csv", "sqlite"}
            )
            if should_fallback_to_local:
                logger.warning("⚠️ SQLBot 上游接口异常，自动回退到本地 native/smoke 引擎")
                try:
                    local_state = _run_local_native(state)
                    local_kind = "native"
                except Exception:
                    local_state = _run_local_smoke(state)
                    local_kind = "smoke"
                local_state["bridge_metadata"] = {
                    "fallback": f"{local_kind}_after_bridge_error",
                    "bridge_error": bridge_error,
                    "stdout": bridge_result.get("stdout", ""),
                    "stderr": bridge_result.get("stderr", ""),
                }
                local_elapsed = max(
                    float(local_state.get("execution_time", 0.0)) - float(state.execution_time or 0.0),
                    0.0,
                )
                local_state["execution_time"] = float(state.execution_time or 0.0) + elapsed + local_elapsed
                return local_state

            return {
                "success": bool(result.get("success", False)),
                "final_answer": result.get("final_answer", "") or "",
                "summary": result.get("final_answer", "") or "",
                "sql_history": result.get("sql_history", []) or [],
                "last_sql": result.get("last_sql", "") or "",
                "query_result_data": result.get("query_result_data"),
                "export_data": result.get("export_data"),
                "error": bridge_error,
                "error_logs": [msg for msg in [result.get("error"), bridge_result.get("error")] if msg],
                "bridge_metadata": {
                    "stdout": bridge_result.get("stdout", ""),
                    "stderr": bridge_result.get("stderr", ""),
                },
                "execution_path": "legacy",
                "execution_time": state.execution_time + elapsed,
            }

        async def materialize_result_node(state: ExtractionState) -> ExtractionState:
            logger.info("📦 开始落地取数结果...")
            output_dir = Path(state.res_path) / "results"
            output_dir.mkdir(parents=True, exist_ok=True)

            materialized_files = []
            data_format = (state.data_format or "json").lower()
            export_data = state.export_data or {}
            query_result = state.query_result_data or export_data
            has_csv_content = bool(export_data.get("content"))
            has_rows = bool((export_data.get("data") or query_result.get("data") or []))

            if state.output_mode == "data" and (has_csv_content or has_rows):
                if data_format == "csv":
                    csv_path = output_dir / "query_result.csv"
                    content = export_data.get("content")
                    if content:
                        csv_path.write_text(content, encoding="utf-8")
                    else:
                        rows = export_data.get("data") or query_result.get("data") or []
                        columns = export_data.get("columns") or query_result.get("columns") or []
                        fieldnames = columns or (list(rows[0].keys()) if rows else [])
                        with open(csv_path, "w", encoding="utf-8", newline="") as f:
                            writer = csv.DictWriter(f, fieldnames=fieldnames)
                            if fieldnames:
                                writer.writeheader()
                            for row in rows:
                                writer.writerow(row)
                    materialized_files.append(str(csv_path))
                else:
                    json_path = output_dir / "query_result.json"
                    payload = export_data or query_result
                    json_path.write_text(
                        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                        encoding="utf-8",
                    )
                    materialized_files.append(str(json_path))

            if state.final_answer:
                summary_path = output_dir / "summary.txt"
                summary_path.write_text(state.final_answer, encoding="utf-8")
                materialized_files.append(str(summary_path))

            return {"materialized_file_paths": materialized_files}

        def should_materialize(state: ExtractionState) -> Literal["materialize_result", "_end_"]:
            export_data = state.export_data or {}
            query_result = state.query_result_data or {}
            has_result_payload = bool(export_data.get("content")) or bool(export_data.get("data")) or bool(query_result.get("data"))
            if state.final_answer or has_result_payload:
                return "materialize_result"
            return "_end_"

        nodes = {
            "intent_understanding": intent_understanding_node,
            "sqlbot_execute": sqlbot_execute_node,
            "materialize_result": materialize_result_node,
            "_end_": lambda state: state,
        }

        edges = [
            ("intent_understanding", "sqlbot_execute"),
            ("materialize_result", "_end_"),
        ]

        conditional_edges = {
            "sqlbot_execute": should_materialize,
        }

        builder.add_nodes(
            nodes,
            role_mapping={"intent_understanding": extraction_role},
        ).add_edges(edges).add_conditional_edges(conditional_edges)
        workflow = builder.build()
        logger.info("✅ extraction 工作流构建完成")
        return workflow
