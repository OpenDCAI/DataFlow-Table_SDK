"""
AnalysisWorkflow - Multi-dataset Analysis Insight Workflow

Orchestrates the full pipeline:
data_profiling → heuristic_exploration → formal_annotation
→ background_crossover → numerical_crossover → viewpoint_crossover → finalizer

analysis_trace is accumulated throughout all nodes for traceability.
"""

import json
import re
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from langchain_core.messages import HumanMessage, SystemMessage

from tableagent.logger import get_logger
from tableagent.trajectory import TrajectoryManager
from tableagent.config import Config
from tableagent.core.factory import create_agent_with_config
from tableagent.code_executor import safe_exec_code
from tableagent.llm.text import extract_token_usage_from_response
from tableagent.graph.graph_builder import GenericGraphBuilder

# Register custom strategy before creating agents
import tableflows.analysis.strategy  # noqa: F401

from tableflows.analysis.agent import (
    CrossoverAgent,
    InsightGenerator,
    Synthesizer,
)
from tableflows.analysis.prompts.pt_analysis_repo import (
    DataQualityEvaluator,
    CrossDatasetAnalyst,
)
from tableflows.analysis.state import AnalysisState, AnalysisRequest
from tableflows.analysis.utils.dataloader import DataSourceReader, profile_single_csv
from tableflows.analysis.utils.schema import get_schema, schema_to_str
from tableflows.analysis.utils.config import BRANCH_DEPTH, MAX_QUESTIONS, SCORING_WEIGHTS

logger = get_logger(__name__)


def _get_request(state: Dict[str, Any]) -> AnalysisRequest:
    """Extract AnalysisRequest from state dict (handles nested dict from asdict())."""
    req = state.get("request", {})
    if isinstance(req, dict):
        return AnalysisRequest(**req)
    return req


class AnalysisWorkflow:

    def __init__(self, config: Optional[Dict[str, Any]] = None):
        from pathlib import Path
        config_path = Path(__file__).parent / "config.yaml"
        self._yaml_config = Config(str(config_path))
        self._config = config or {}
        self.api_configs = {"openai": self._yaml_config.get("api.openai")}
        self.font_path = os.path.join(os.path.dirname(__file__), "utils", "simhei.ttf")
        self.run_timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.output_dir = self._config.get("output_dir", "./output")
        self.trajectory_manager = TrajectoryManager(
            output_dir=self._config.get("trajectory_dir", "./trajectories")
        )

    @property
    def config(self) -> Dict[str, Any]:
        return getattr(self, "_config", {})

    @config.setter
    def config(self, value: Dict[str, Any]):
        self._config = value

    @property
    def name(self) -> str:
        return "analysis_workflow"

    @property
    def description(self) -> str:
        return "Multi-dataset analysis insight workflow"

    def build_workflow(self):
        logger.info("🔧 构建 Analysis Workflow")

        # Create GenericGraphBuilder
        builder = GenericGraphBuilder(
            state_model=AnalysisState,
            entry_point="data_profiling"
        )

        # Create agent instances
        logger.info("📌 步骤1: 创建 Agent 实例")
        crossover_agent = create_agent_with_config(
            CrossoverAgent, self.api_configs["openai"]
        )
        insight_generator_agent = create_agent_with_config(
            InsightGenerator,
            self.api_configs["openai"],
            use_custom_strategy=True,
            custom_strategy_name="insight_react"
        )
        synthesizer_agent = create_agent_with_config(
            Synthesizer, self.api_configs["openai"]
        )

        logger.info(
            f"✅ 已创建 Agent: {crossover_agent.role_name}, "
            f"{insight_generator_agent.role_name}, {synthesizer_agent.role_name}"
        )

        # ------------------------------------------------------------------
        # Node functions
        # ------------------------------------------------------------------

        async def data_profiling_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Data profiling: read all datasets, generate schemas and profiles.
            Populates data_registry, data_profiles, data_schemas in state.
            """
            request = _get_request(state)
            logger.info(f"📊 开始数据分析 ({len(request.datasets)} 个数据集)...")

            data_registry = {}
            data_profiles = {}
            data_schemas = {}

            for fp in request.datasets:
                name = Path(fp).stem
                abs_fp = str(Path(fp).resolve())
                data_registry[name] = abs_fp

                try:
                    ext = Path(abs_fp).suffix.lower()
                    if ext in (".json", ".jsonl"):
                        df = DataSourceReader.read_json(abs_fp)
                        schema = get_schema(df)
                        def _safe_nunique(s):
                            try:
                                return int(s.nunique())
                            except TypeError:
                                return -1
                        profile = {
                            "file_path": fp,
                            "file_name": name,
                            "n_rows": len(df),
                            "n_columns": len(df.columns),
                            "column_names": df.columns.tolist(),
                            "column_types": {c: str(dt) for c, dt in df.dtypes.items()},
                            "missing_rates": {c: float(df[c].isna().mean()) for c in df.columns},
                            "nunique": {c: _safe_nunique(df[c]) for c in df.columns},
                            "schema": schema,
                        }
                        for col in df.columns:
                            try:
                                if df[col].nunique() <= 20:
                                    profile[f"value_counts_{col}"] = df[col].value_counts().head(20).to_dict()
                            except TypeError:
                                pass
                        data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                        data_schemas[name] = schema
                        logger.info(f"  {name}: {len(df)} 行, {len(df.columns)} 列")
                    elif ext == ".txt":
                        raw = DataSourceReader._read_raw_text(abs_fp)
                        profile = {
                            "file_path": abs_fp,
                            "file_name": name,
                            "n_rows": 0,
                            "n_columns": 0,
                            "content_length": len(raw),
                            "content_preview": raw[:500],
                            "is_background": True,
                            "note": "TXT file treated as background knowledge",
                        }
                        data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                        data_schemas[name] = []
                        logger.info(f"  {name}: 文本文件, {len(raw)} 字符 (背景知识)")
                    elif ext in (".png", ".jpg", ".jpeg"):
                        # Images: classify via VLM, extract table or treat as background
                        try:
                            result = DataSourceReader.read_image(abs_fp)
                            if hasattr(result, "empty") and not result.empty:
                                # Extracted a table from image
                                df = result
                                schema = get_schema(df)

                                def _img_safe_nunique(s):
                                    try:
                                        return int(s.nunique())
                                    except TypeError:
                                        return -1

                                profile = {
                                    "file_path": abs_fp,
                                    "file_name": name,
                                    "n_rows": len(df),
                                    "n_columns": len(df.columns),
                                    "column_names": df.columns.tolist(),
                                    "column_types": {c: str(dt) for c, dt in df.dtypes.items()},
                                    "missing_rates": {c: float(df[c].isna().mean()) for c in df.columns},
                                    "nunique": {c: _img_safe_nunique(df[c]) for c in df.columns},
                                    "schema": schema,
                                    "is_background": False,
                                    "note": "Table extracted from image via VLM",
                                }
                                for col in df.columns:
                                    try:
                                        if df[col].nunique() <= 20:
                                            profile[f"value_counts_{col}"] = df[col].value_counts().head(20).to_dict()
                                    except TypeError:
                                        pass
                                data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                                data_schemas[name] = schema
                                logger.info(f"  {name}: 图片表格, {len(df)} 行, {len(df.columns)} 列")
                            elif isinstance(result, dict):
                                # Chart or other image → background knowledge
                                profile = {
                                    "file_path": abs_fp,
                                    "file_name": name,
                                    "n_rows": 0,
                                    "n_columns": 0,
                                    "is_background": True,
                                    "content": result.get("content", ""),
                                    "content_source_type": result.get("source_type", "image"),
                                    "note": f"Image treated as background knowledge (type: {result.get('type', 'unknown')})",
                                }
                                data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                                data_schemas[name] = []
                                logger.info(f"  {name}: 图片背景知识, 类型={result.get('type', 'unknown')}")
                            else:
                                raise ValueError("Unexpected read_image return type")
                        except Exception as e:
                            logger.warning(f"  ⚠️ 图片分析失败 {abs_fp}: {e}，作为背景知识处理")
                            profile = {
                                "file_path": abs_fp,
                                "file_name": name,
                                "n_rows": 0,
                                "n_columns": 0,
                                "is_background": True,
                                "content": f"[图片处理失败] {abs_fp}: {e}",
                                "note": "Image profiling failed, treated as background",
                            }
                            data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                            data_schemas[name] = []
                    elif ext == ".db":
                        # SQLite database: extract table names and column schemas
                        import sqlite3
                        try:
                            with sqlite3.connect(abs_fp) as conn:
                                cursor = conn.cursor()
                                cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
                                table_names = [row[0] for row in cursor.fetchall()]
                                all_columns = {}
                                for tbl in table_names:
                                    cursor.execute(f"PRAGMA table_info({tbl});")
                                    cols = [{"name": r[1], "type": r[2] or "TEXT"} for r in cursor.fetchall()]
                                    all_columns[tbl] = cols
                            profile = {
                                "file_path": abs_fp,
                                "file_name": name,
                                "db_tables": table_names,
                                "db_schema": all_columns,
                                "is_background": False,
                                "note": f"SQLite database with {len(table_names)} table(s): {', '.join(table_names)}",
                            }
                            data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                            # Use first table's schema as the primary schema
                            first_table = table_names[0] if table_names else ""
                            schema = [
                                {
                                    "name": c["name"],
                                    "dtype": c["type"],
                                    "type": c["type"],
                                    "nullable": True,
                                    "nunique": None,
                                    "missing_rate": 0.0,
                                    "sample_values": [],
                                }
                                for c in all_columns.get(first_table, [])
                            ]
                            data_schemas[name] = schema
                            logger.info(f"  {name}: SQLite 数据库, 表={table_names}")
                        except Exception as db_err:
                            logger.warning(f"  ⚠️ SQLite 分析失败 {abs_fp}: {db_err}，作为背景知识处理")
                            profile = {
                                "file_path": abs_fp,
                                "file_name": name,
                                "is_background": True,
                                "error": str(db_err),
                                "note": f"SQLite DB could not be profiled: {db_err}",
                            }
                            data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                            data_schemas[name] = []
                    else:
                        profile = profile_single_csv(abs_fp)
                        profile["is_background"] = False
                        data_profiles[name] = json.dumps(profile, ensure_ascii=False)
                        data_schemas[name] = profile.get("schema", [])
                        logger.info(f"  ✅ {name}: {profile.get('n_rows', '?')} 行, {profile.get('n_columns', '?')} 列")
                except Exception as e:
                    logger.warning(f"  ⚠️ 分析失败 {abs_fp}: {e}，创建备用 profile")
                    data_profiles[name] = json.dumps({
                        "file_path": abs_fp,
                        "file_name": name,
                        "n_rows": 0,
                        "n_columns": 0,
                        "error": str(e),
                        "is_background": True,
                    }, ensure_ascii=False)
                    data_schemas[name] = []

            return {
                "data_registry": data_registry,
                "data_profiles": data_profiles,
                "data_schemas": data_schemas,
                "analysis_trace": [{
                    "node": "data_profiling",
                    "agent": "DataProfiling",
                    "action": "profiling_complete",
                    "output": {"n_datasets": len(request.datasets)},
                    "timestamp": time.time(),
                }],
            }

        async def heuristic_exploration_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Single-dataset deep exploration: for each dataset, run InsightReActStrategy
            to generate questions → code → execute → interpret insights.

            Uses InsightGenerator agent with insight_react custom strategy.
            """
            import pandas as pd

            logger.info("🔍 开始启发式探索...")

            data_registry = state.get("data_registry", {})
            data_schemas = state.get("data_schemas", {})
            data_profiles = state.get("data_profiles", {})
            global_goal = state.get("global_goal", "")
            branch_depth = state.get("branch_depth", BRANCH_DEPTH)
            max_questions = state.get("max_questions", MAX_QUESTIONS)
            output_mode = state.get("output_mode", "concise")

            raw_insights = []
            trace_entries = []

            for name, path in data_registry.items():
                schema = data_schemas.get(name, [])
                profile_str = data_profiles.get(name, "{}")
                schema_str = schema_to_str(schema) if schema else "(no schema)"
                try:
                    profile_dict = json.loads(profile_str) if isinstance(profile_str, str) else (profile_str or {})
                except (json.JSONDecodeError, TypeError):
                    profile_dict = {}

                logger.info(f"  启发式探索: {name} ({path})")

                try:
                    if profile_dict.get("is_background"):
                        background_content = profile_dict.get("content", "") or profile_dict.get("content_preview", "")
                        background_answer = background_content[:4000] if background_content else "背景文件（无可用结构化数据）"
                        raw_insights.append({
                            "agent_name": name,
                            "question": "",
                            "questions": [],
                            "answer": background_answer,
                            "insight": background_answer,
                            "schema": schema_str,
                            "profile": profile_str,
                            "key_metrics": [],
                            "react_trace": [],
                            "insights": [],
                            "is_background": True,
                        })
                        trace_entries.append({
                            "node": "heuristic_exploration",
                            "agent": "InsightGenerator",
                            "action": f"explore_{name}_background_skip",
                            "output": {"dataset": name, "is_background": True},
                            "timestamp": time.time(),
                        })
                        logger.info(f"    跳过背景数据集的代码生成: {name}")
                        continue

                    # Load data for this dataset to pass to the agent
                    ext = Path(path).suffix.lower()
                    if ext in (".json", ".jsonl"):
                        df = DataSourceReader.read_json(path)
                    elif ext == ".csv":
                        df = pd.read_csv(path, encoding="utf-8", low_memory=False)
                    else:
                        df = None

                    # Prepare agent state: create a minimal MainState-like object
                    # Note: directly pass state to agent.execute (following processing/workflow.py pattern)
                    from tableagent.state import MainState
                    agent_state = MainState()
                    agent_state.request = state.request
                    agent_state.agent_results = {}
                    agent_state.temp_data = {}
                    # Initialize attributes required by InsightReActStrategy
                    agent_state.analysis_trace = []
                    agent_state.generated_codes = []
                    agent_state.error_logs = []
                    agent_state.execution_time = 0.0

                    # Run InsightGenerator with insight_react strategy
                    # Pass branch_depth and max_questions to enable multi-round Q&A
                    start_time = time.time()
                    agent_state = await insight_generator_agent.execute(
                        agent_state,
                        schema=schema_str,
                        goal=global_goal,
                        question="",  # Empty -> trigger question recommendation
                        context=profile_str,
                        file_path=path,
                        db_tables=profile_dict.get("db_tables", []),
                        output_folder=str(
                            (
                                Path("trajectories")
                                / "analysis"
                                / self.run_timestamp
                                / name
                            ).resolve()
                        ),
                        font_path=self.font_path,
                        branch_depth=branch_depth,
                        max_questions=max_questions,
                    )
                    elapsed = time.time() - start_time

                    agent_result = agent_state.agent_results.get(
                        insight_generator_agent.role_name, {}
                    )
                    result_dict = agent_result.get("results", {})
                    react_trace = result_dict.get("react_trace", [])
                    answer_text = result_dict.get("answer", "")
                    exec_time = result_dict.get("execution_time", 0.0)
                    insights = result_dict.get("insights", [])
                    questions = result_dict.get("questions", [])

                    # Extract key metrics from react_trace (new format: question-level steps)
                    key_metrics = []
                    for q_entry in react_trace:
                        if isinstance(q_entry, dict) and q_entry.get("steps"):
                            for step in q_entry["steps"]:
                                if step.get("type") == "interpreted":
                                    key_metrics.append({
                                        "question": q_entry.get("question", ""),
                                        "answer": step.get("answer", ""),
                                        "insight": step.get("insight", ""),
                                    })

                    raw_insights.append({
                        "agent_name": name,
                        "question": questions[0] if questions else "",
                        "questions": questions,
                        "answer": answer_text,
                        "insight": "\n".join(
                            f"- {i.get('insight', '')}" for i in insights if i.get("insight")
                        ) if insights else answer_text,
                        "schema": schema_str,
                        "profile": profile_str,
                        "key_metrics": key_metrics,
                        "react_trace": react_trace,
                        "insights": insights,
                        "is_background": False,
                    })

                    trace_entries.append({
                        "node": "heuristic_exploration",
                        "agent": "InsightGenerator",
                        "action": f"explore_{name}",
                        "output": {
                            "dataset": name,
                            "schema_len": len(schema_str),
                            "profile_size": len(profile_str),
                            "react_steps": len(react_trace),
                            "execution_time": exec_time,
                        },
                        "timestamp": time.time(),
                    })

                    logger.info(
                        f"    Completed {name}: {len(react_trace)} ReAct steps, "
                        f"{exec_time:.1f}s"
                    )

                except Exception as e:
                    logger.warning(f"    ⚠️ 探索失败 {name}: {e}")
                    raw_insights.append({
                        "agent_name": name,
                        "question": "",
                        "answer": "",
                        "insight": f"Exploration failed: {e}",
                        "schema": schema_str,
                        "profile": profile_str,
                        "key_metrics": [],
                        "react_trace": [],
                    })
                    trace_entries.append({
                        "node": "heuristic_exploration",
                        "agent": "InsightGenerator",
                        "action": f"explore_{name}_failed",
                        "output": {"dataset": name, "error": str(e)},
                        "timestamp": time.time(),
                    })

            return {
                "raw_single_insights": raw_insights,
                "analysis_trace": trace_entries,
            }

        async def formal_annotation_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Formal annotation: LLM classifies each dataset as Primary / Secondary
            based on quality, relevance to global goal, and richness.
            """
            from tableflows.analysis.utils.scoring import (
                calculate_hybrid_score,
                classify_priority,
            )

            logger.info("🏷️ 开始正式标注...")

            global_goal = state.get("global_goal", "")
            raw_single_insights = state.get("raw_single_insights", [])

            objective_scores = {}
            semantic_scores = {}
            hybrid_scores = {}
            priorities = {}
            formal_labels = {}
            trace_entries = []

            for insight in raw_single_insights:
                name = insight.get("agent_name", "")
                schema = insight.get("schema", "")
                profile_str = insight.get("profile", "{}")

                # Parse profile to get objective data
                try:
                    profile = json.loads(profile_str) if isinstance(profile_str, str) else profile_str
                except (json.JSONDecodeError, TypeError):
                    profile = {}

                agent_data = {
                    "row_count": profile.get("n_rows", 0),
                    "col_count": profile.get("n_columns", 0),
                    "missing_rate": sum(profile.get("missing_rates", {}).values()) / max(len(profile.get("missing_rates", {})), 1),
                    "has_time_dim": any(
                        kw in schema.lower()
                        for kw in ["date", "time", "timestamp", "year", "month"]
                    ),
                }

                # Compute objective and semantic scores
                from tableflows.analysis.utils.scoring import (
                    calculate_objective_score,
                    calculate_semantic_relevance,
                )
                obj_score = calculate_objective_score(agent_data)
                sem_score = calculate_semantic_relevance(schema, global_goal)

                # LLM evaluation for formal label
                prompt = DataQualityEvaluator.task_prompt.format(
                    global_goal=global_goal,
                    name=name,
                    schema=schema,
                )

                try:
                    llm = synthesizer_agent.create_llm(state, bind_post_tools=False)
                    messages = [
                        SystemMessage(content=DataQualityEvaluator.system_prompt),
                        HumanMessage(content=prompt)
                    ]
                    response = await llm.ainvoke(messages)
                    raw_response = response.content if hasattr(response, "content") else str(response)

                    # Extract label
                    match = re.search(r'"label"\s*:\s*"([^"]+)"', raw_response, re.IGNORECASE)
                    label = match.group(1) if match else ("Primary" if obj_score + sem_score > 0.7 else "Secondary")

                    self.trajectory_manager.collector.on_llm_call(
                        model=synthesizer_agent.model_name,
                        messages=messages,
                        response=response,
                        token_usage=extract_token_usage_from_response(response),
                        temperature=synthesizer_agent.temperature,
                    )
                except Exception as e:
                    logger.warning(f"  ⚠️ LLM 标注失败 {name}: {e}，使用备用方案")
                    label = "Primary" if obj_score + sem_score > 0.7 else "Secondary"

                # Compute hybrid score
                llm_score = 0.5 if label == "Primary" else 0.3
                hybrid = calculate_hybrid_score(agent_data, schema, global_goal, llm_score)
                priority = classify_priority(hybrid)

                objective_scores[name] = obj_score
                semantic_scores[name] = sem_score
                hybrid_scores[name] = hybrid
                priorities[name] = priority
                formal_labels[name] = label

                trace_entries.append({
                    "node": "formal_annotation",
                    "agent": "LLM_Evaluator",
                    "action": f"classify_{name}",
                    "output": {
                        "name": name,
                        "label": label,
                        "priority": priority,
                        "hybrid_score": hybrid,
                    },
                    "timestamp": time.time(),
                })

            return {
                "objective_scores": objective_scores,
                "semantic_scores": semantic_scores,
                "hybrid_scores": hybrid_scores,
                "formal_labels": formal_labels,
                "analysis_trace": trace_entries,
            }

        async def background_crossover_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Agent-to-agent cross-annotation.
            Each Primary agent reviews other agents' reports and provides cross-domain insights.
            Uses CrossoverAgent to generate annotations.
            """
            logger.info("🔄 开始背景交叉分析...")

            data_registry = state.get("data_registry", {})
            raw_single_insights = state.get("raw_single_insights", [])
            formal_labels = state.get("formal_labels", {})
            hybrid_scores = state.get("hybrid_scores", {})
            global_goal = state.get("global_goal", "")

            annotated_reports = []
            trace_entries = []

            # Sort: Primary first, then Secondary by score descending
            sorted_insights = sorted(
                raw_single_insights,
                key=lambda x: (
                    0 if formal_labels.get(x["agent_name"]) == "Primary" else 1,
                    -hybrid_scores.get(x["agent_name"], 0.0),
                ),
            )

            for insight in sorted_insights:
                author_name = insight.get("agent_name", "")
                author_schema = insight.get("schema", "")
                author_insight = insight.get("insight", "")
                author_summary = insight.get("answer", author_insight)

                # Annotate all other agents
                for other in raw_single_insights:
                    target_name = other.get("agent_name", "")
                    if target_name == author_name:
                        continue

                    target_insight = other.get("insight", "")
                    target_summary = other.get("answer", target_insight)
                    target_schema = other.get("schema", "")

                    # Build crossover agent prompt
                    prompt = (
                        f"[ROLE] You are a domain expert and critical reviewer.\n\n"
                        f"Your domain: {author_name}\n"
                        f"Your data schema:\n{author_schema}\n\n"
                        f"Target agent: {target_name}\n"
                        f"Target summary: {target_summary}\n\n"
                        f"[TASK] Provide critical comments or cross-domain insights.\n"
                        f"Focus on:\n"
                        f"1. Missing perspectives your data might provide\n"
                        f"2. Potential data quality issues\n"
                        f"3. Alternative interpretations\n"
                        f"4. Connections to broader context\n\n"
                        f"If you have no meaningful comments, respond with 'no comment'.\n"
                        f"Output: <comment>Your feedback</comment>"
                    )

                    try:
                        llm = crossover_agent.create_llm(state, bind_post_tools=False)
                        messages = [
                            SystemMessage(content="You are a domain expert and critical reviewer."),
                            HumanMessage(content=prompt),
                        ]
                        response = await llm.ainvoke(messages)
                        raw_response = response.content if hasattr(response, "content") else str(response)

                        self.trajectory_manager.collector.on_llm_call(
                            model=crossover_agent.model_name,
                            messages=messages,
                            response=response,
                            token_usage=extract_token_usage_from_response(response),
                            temperature=crossover_agent.temperature,
                        )

                        # Extract comment
                        match = re.search(r"<comment>(.*?)</comment>", raw_response, re.DOTALL | re.IGNORECASE)
                        comment = match.group(1).strip() if match else ""
                        if not comment or comment.lower() == "no comment":
                            comment = ""

                    except Exception as e:
                        logger.warning(f"  ⚠️ 交叉标注失败 {author_name}→{target_name}: {e}")
                        comment = ""

                    if comment:
                        annotated_reports.append({
                            "author_agent": author_name,
                            "target_agent": target_name,
                            "author_summary": author_summary,
                            "target_summary": target_summary,
                            "comment": comment,
                        })

            trace_entries.append({
                "node": "background_crossover",
                "agent": "CrossoverAgent",
                "action": "annotation_complete",
                "output": {"n_annotations": len(annotated_reports)},
                "timestamp": time.time(),
            })

            return {
                "annotated_reports": annotated_reports,
                "analysis_trace": trace_entries,
            }

        async def numerical_crossover_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Numerical cross-dataset computation.
            1. Generate analytical questions across datasets using LLM.
            2. Execute cross-dataset code via InsightGenerator.
            3. Collect results as raw_crossover_insights.
            """
            import pandas as pd

            logger.info("🔢 开始数值交叉分析...")

            data_registry = state.get("data_registry", {})
            data_schemas = state.get("data_schemas", {})
            raw_single_insights = state.get("raw_single_insights", [])
            formal_labels = state.get("formal_labels", {})
            hybrid_scores = state.get("hybrid_scores", {})
            global_goal = state.get("global_goal", "")

            crossover_insights = []
            trace_entries = []

            if len(data_registry) < 2:
                logger.info("  数据集少于2个，跳过数值交叉分析")
                return {
                    "raw_crossover_insights": [],
                    "analysis_trace": [{
                        "node": "numerical_crossover",
                        "agent": "InsightGenerator",
                        "action": "skipped",
                        "output": {"reason": "single dataset"},
                        "timestamp": time.time(),
                    }],
                }

            # Build context for question generation
            context_parts = []
            for insight in raw_single_insights:
                name = insight.get("agent_name", "")
                label = formal_labels.get(name, "Secondary")
                schema = insight.get("schema", "")
                summary = insight.get("answer", insight.get("insight", ""))
                marker = "[PRIMARY]" if label == "Primary" else "[SECONDARY]"
                context_parts.append(f"{marker} Dataset: {name}\nSchema: {schema}\nSummary: {summary[:200]}")
            context_str = "\n\n".join(context_parts)

            # Generate cross-dataset questions using LLM
            prompt = CrossDatasetAnalyst.task_prompt.format(
                global_goal=global_goal,
                context_str=context_str,
                max_questions=MAX_QUESTIONS,
            )

            try:
                llm = insight_generator_agent.create_llm(state, bind_post_tools=False)
                messages = [
                    SystemMessage(content=CrossDatasetAnalyst.system_prompt),
                    HumanMessage(content=prompt),
                ]
                response = await llm.ainvoke(messages)
                raw_response = response.content if hasattr(response, "content") else str(response)

                self.trajectory_manager.collector.on_llm_call(
                    model=insight_generator_agent.model_name,
                    messages=messages,
                    response=response,
                    token_usage=extract_token_usage_from_response(response),
                    temperature=insight_generator_agent.temperature,
                )

                questions = re.findall(r"<question>(.*?)</question>", raw_response, re.DOTALL | re.IGNORECASE)
                questions = [q.strip() for q in questions if q.strip()]

            except Exception as e:
                logger.warning(f"  ⚠️ 问题生成失败: {e}")
                questions = []

            logger.info(f"  生成了 {len(questions)} 个跨数据集问题")

            # Execute each cross-dataset question
            all_schemas = []
            all_paths = []
            for name, path in data_registry.items():
                schema = data_schemas.get(name, [])
                all_schemas.append(schema)
                all_paths.append(path)

            combined_schema = "\n".join(
                f"Dataset {i+1} ({name}): {schema_to_str(s)}"
                for i, (name, s) in enumerate(zip(data_registry.keys(), all_schemas))
            )

            # Collect db_tables from all datasets that are SQLite
            db_tables = []
            data_profiles = state.get("data_profiles", {})
            for name in data_registry:
                pstr = data_profiles.get(name, "{}")
                try:
                    p = json.loads(pstr) if isinstance(pstr, str) else pstr
                except (json.JSONDecodeError, TypeError):
                    p = {}
                if p.get("db_tables"):
                    db_tables.extend(p["db_tables"])

            for q_idx, question in enumerate(questions[:MAX_QUESTIONS]):
                logger.info(f"  Crossover Q{q_idx+1}: {question[:80]}")

                # Run InsightGenerator for this question
                try:
                    from tableagent.state import MainState
                    agent_state = MainState()
                    agent_state.request = state.request
                    agent_state.agent_results = {}
                    agent_state.temp_data = {}
                    agent_state.analysis_trace = []
                    agent_state.generated_codes = []
                    agent_state.error_logs = []
                    agent_state.execution_time = 0.0

                    agent_state = await insight_generator_agent.execute(
                        agent_state,
                        schema=combined_schema,
                        goal=global_goal,
                        question=question,
                        file_path=json.dumps(list(data_registry.values())),
                        db_tables=db_tables,
                        output_folder=str(
                            (
                                Path("trajectories")
                                / "analysis"
                                / self.run_timestamp
                                / "crossover"
                            ).resolve()
                        ),
                        font_path=self.font_path,
                    )

                    agent_result = agent_state.agent_results.get(
                        insight_generator_agent.role_name, {}
                    )
                    result_dict = agent_result.get("results", {})
                    answer_text = result_dict.get("answer", "")
                    exec_time = result_dict.get("execution_time", 0.0)
                    react_trace = result_dict.get("react_trace", [])

                    crossover_insights.append({
                        "question": question,
                        "result": answer_text,
                        "insight": answer_text,
                        "datasets": list(data_registry.keys()),
                        "execution_time": exec_time,
                    })

                except Exception as e:
                    logger.warning(f"  ⚠️ 跨数据集执行失败 Q{q_idx+1}: {e}")
                    crossover_insights.append({
                        "question": question,
                        "result": f"Execution failed: {e}",
                        "insight": "",
                        "datasets": list(data_registry.keys()),
                        "error": str(e),
                    })

            trace_entries.append({
                "node": "numerical_crossover",
                "agent": "InsightGenerator",
                "action": "crossover_complete",
                "output": {"n_questions": len(questions), "n_results": len(crossover_insights)},
                "timestamp": time.time(),
            })

            return {
                "raw_crossover_insights": crossover_insights,
                "analysis_trace": trace_entries,
            }

        async def viewpoint_crossover_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Synthesizer integrates all reports + annotations + cross-dataset findings
            into final pred_insights + pred_summary.
            Uses Synthesizer agent with JSON parser.
            """
            raw_single_insights = state.get("raw_single_insights", [])
            annotated_reports = state.get("annotated_reports", [])
            raw_crossover_insights = state.get("raw_crossover_insights", [])
            formal_labels = state.get("formal_labels", {})
            hybrid_scores = state.get("hybrid_scores", {})
            global_goal = state.get("global_goal", "")
            output_mode = state.get("output_mode", "concise")
            background_pool = state.get("background_knowledge_pool", [])

            context_parts = []

            # Sort: Primary first
            sorted_insights = sorted(
                raw_single_insights,
                key=lambda x: (
                    0 if formal_labels.get(x["agent_name"]) == "Primary" else 1,
                    -hybrid_scores.get(x["agent_name"], 0.0),
                ),
            )

            for insight in sorted_insights:
                name = insight.get("agent_name", "")
                label = formal_labels.get(name, "Secondary")
                marker = "[PRIMARY]" if label == "Primary" else "[SECONDARY]"
                context_parts.append(
                    f"{marker} Dataset: {name}\n"
                    f"Schema: {insight.get('schema', '')}\n"
                    f"Summary: {insight.get('answer', insight.get('insight', ''))}\n"
                )

            # Add annotations
            for report in annotated_reports:
                author = report.get("author_agent", "")
                target = report.get("target_agent", "")
                comment = report.get("comment", "")
                if comment:
                    context_parts.append(
                        f"Annotation: [{author}] → [{target}]\n"
                        f"Comment: {comment}\n"
                    )

            # Add cross-dataset results
            for cross in raw_crossover_insights:
                context_parts.append(
                    f"Cross-dataset: {cross.get('question', '')}\n"
                    f"Finding: {cross.get('result', '')}\n"
                )

            full_context = "\n---\n".join(context_parts)

            # Build background info
            if background_pool:
                bg_parts = []
                for bg in background_pool:
                    src = bg.get("source", "Unknown")
                    content = bg.get("content", "")
                    if output_mode == "concise" and len(content) > 500:
                        content = content[:500] + "... [truncated]"
                    bg_parts.append(f"[{src}]\n{content}")
                background_info = "\n\n".join(bg_parts)
            else:
                background_info = "No additional background information available."

            # Build synthesizer prompt
            synthesizer_prompt = (
                f"[分析内容]\n{full_context}\n\n"
                f"[背景知识]\n{background_info}\n\n"
                f"[输出模式: {output_mode}]\n\n"
                f"[JSON 输出格式]\n"
                f'{{"insights": ["Trend: 中文内容", "Comparison: 中文内容", ...], '
                f'"summary": "综合摘要（中文撰写）", "detailed_appendix": {{}}}}\n\n'
                f"重要：insights 和 summary 必须用**中文**撰写。"
            )

            pred_insights = []
            pred_summary = ""
            detailed_appendix = {}
            trace_entries = []

            try:
                llm = synthesizer_agent.create_llm(state, bind_post_tools=False)
                messages = [
                    SystemMessage(content="你是首席战略分析师，综合多 Agent 报告生成最终洞察。"),
                    HumanMessage(content=synthesizer_prompt),
                ]
                response = await llm.ainvoke(messages)
                raw_response = response.content if hasattr(response, "content") else str(response)

                self.trajectory_manager.collector.on_llm_call(
                    model=synthesizer_agent.model_name,
                    messages=messages,
                    response=response,
                    token_usage=extract_token_usage_from_response(response),
                    temperature=synthesizer_agent.temperature,
                )

                # Parse JSON from response
                json_match = re.search(r"\{.*\}", raw_response, re.DOTALL)
                if json_match:
                    result = json.loads(json_match.group())
                    pred_insights = result.get("insights", [])
                    pred_summary = result.get("summary", "")
                    if output_mode == "detailed":
                        detailed_appendix = result.get("detailed_appendix", {})
                        if not detailed_appendix:
                            detailed_appendix = {
                                "raw_single_insights": raw_single_insights,
                                "annotated_reports": annotated_reports,
                                "raw_crossover_insights": raw_crossover_insights,
                            }
                else:
                    # Fallback: extract lines starting with -
                    pred_insights = [
                        line.strip().lstrip("- ")
                        for line in raw_response.split("\n")
                        if line.strip().startswith("-")
                    ]
                    pred_summary = "Auto-generated summary."

            except json.JSONDecodeError as e:
                logger.warning(f"  Synthesizer JSON parse error: {e}")
                pred_insights = []
                pred_summary = "Synthesis failed."
            except Exception as e:
                logger.warning(f"  ⚠️ 综合分析失败: {e}")
                pred_insights = []
                pred_summary = f"Synthesis error: {e}"

            trace_entries.append({
                "node": "viewpoint_crossover",
                "agent": "Synthesizer",
                "action": "synthesis_complete",
                "output": {"n_insights": len(pred_insights)},
                "timestamp": time.time(),
            })

            return {
                "pred_insights": pred_insights,
                "pred_summary": pred_summary,
                "detailed_appendix": detailed_appendix,
                "analysis_trace": trace_entries,
            }

        async def single_dataset_finalizer_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Single-dataset finalizer: extract insights from heuristic_exploration results.
            """
            raw_single_insights = state.get("raw_single_insights", [])

            # Extract insights from the single dataset
            pred_insights = []
            pred_summary = ""

            if raw_single_insights:
                insight_data = raw_single_insights[0]
                insights_list = insight_data.get("insights", [])
                answer = insight_data.get("answer", "")

                # Convert insights to list format
                for ins in insights_list:
                    if isinstance(ins, dict) and ins.get("insight"):
                        pred_insights.append(ins["insight"])

                pred_summary = answer if answer else "\n".join(pred_insights[:3])

            # Save result
            output_files = []
            result_data = {
                "analysis_trace": list(state.get("analysis_trace", [])),
                "raw_single_insights": raw_single_insights,
                "pred_insights": pred_insights,
                "pred_summary": pred_summary,
                "success": True,
            }
            result_path = Path(self.output_dir) / f"analysis_{self.run_timestamp}" / "results" / "analysis_result.json"
            result_path.parent.mkdir(parents=True, exist_ok=True)
            with open(result_path, "w", encoding="utf-8") as f:
                json.dump(result_data, f, ensure_ascii=False, indent=2, default=str)
            output_files.append(str(result_path))

            return {
                "pred_insights": pred_insights,
                "pred_summary": pred_summary,
                "output_files": output_files,
                "trajectory_path": str(result_path),
                "success": True,
                "analysis_trace": [{
                    "node": "single_dataset_finalizer",
                    "agent": "Finalizer",
                    "action": "export_complete",
                    "output": {"result_path": str(result_path)},
                    "timestamp": time.time(),
                }],
            }

        async def finalizer_node(state: Dict[str, Any]) -> Dict[str, Any]:
            """
            Multi-dataset finalizer: export results and trajectory.
            """
            logger.info("📝 开始生成最终报告...")

            output_files = []

            # Save analysis result as JSON
            result_data = {
                "analysis_trace": list(state.get("analysis_trace", [])),
                "raw_single_insights": list(state.get("raw_single_insights", [])),
                "raw_crossover_insights": list(state.get("raw_crossover_insights", [])),
                "pred_insights": list(state.get("pred_insights", [])),
                "pred_summary": state.get("pred_summary", ""),
                "error_logs": list(state.get("error_logs", [])),
                "execution_time": state.get("execution_time", 0.0),
                "success": True,
            }
            result_path = Path(self.output_dir) / f"analysis_{self.run_timestamp}" / "results" / "analysis_result.json"
            result_path.parent.mkdir(parents=True, exist_ok=True)
            with open(result_path, "w", encoding="utf-8") as f:
                json.dump(result_data, f, ensure_ascii=False, indent=2, default=str)
            output_files.append(str(result_path))

            return {
                "output_files": output_files,
                "trajectory_path": str(result_path),
                "success": True,
                "analysis_trace": [{
                    "node": "finalizer",
                    "agent": "Finalizer",
                    "action": "export_complete",
                    "output": {"result_path": str(result_path)},
                    "timestamp": time.time(),
                }],
            }

        # ------------------------------------------------------------------
        # Routing function
        # ------------------------------------------------------------------

        def route_after_exploration(state: Dict[str, Any]) -> str:
            """Route based on number of datasets."""
            request = _get_request(state)
            if len(request.datasets) == 1:
                return "single_dataset_finalizer"
            else:
                return "formal_annotation"

        # ------------------------------------------------------------------
        # Build graph
        # ------------------------------------------------------------------
        logger.info("📌 步骤2: 构建工作流图")

        nodes = {
            "data_profiling": data_profiling_node,
            "heuristic_exploration": heuristic_exploration_node,
            "single_dataset_finalizer": single_dataset_finalizer_node,
            "formal_annotation": formal_annotation_node,
            "background_crossover": background_crossover_node,
            "numerical_crossover": numerical_crossover_node,
            "viewpoint_crossover": viewpoint_crossover_node,
            "finalizer": finalizer_node,
            "_end_": lambda state: state,
        }

        edges = [
            ("data_profiling", "heuristic_exploration"),
            ("single_dataset_finalizer", "_end_"),
            ("formal_annotation", "background_crossover"),
            ("background_crossover", "numerical_crossover"),
            ("numerical_crossover", "viewpoint_crossover"),
            ("viewpoint_crossover", "finalizer"),
            ("finalizer", "_end_"),
        ]

        conditional_edges = {
            "heuristic_exploration": route_after_exploration,
        }

        builder.add_nodes(nodes).add_edges(edges).add_conditional_edges(conditional_edges)

        logger.info("✅ 工作流图构建完成")
        return builder.build()
