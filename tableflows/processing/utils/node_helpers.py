"""
Helper utilities to reduce duplication inside node implementations.

This module re-exports utilities from tableagent.core for backward compatibility
and provides table-processing-specific helpers.
"""
from __future__ import annotations
import os
from pathlib import Path
import json
from typing import List, Tuple, Dict, Any

from tableagent.core import (
    parse_react_output,
    build_observation_payload,
    observation_to_message,
    truncate_for_log,
    extract_python_code_block,
    get_config,
)
from tableagent.logger import get_logger

logger = get_logger(__name__)


def write_code_file(res_path: str, code: str) -> Path:
    """Write code to a file"""
    code_path = os.path.join(res_path, 'generated_code.py')
    Path(code_path).write_text(code, encoding="utf-8")
    return Path(code_path)


def _ensure_paths(res_path: str) -> Tuple[str, str]:
    from tableflows.processing.utils.utils import get_paths
    return get_paths(res_path)


def _write_eval_result(state: Dict):
    """Write evaluation result to file"""
    llm_tracker = state["llm_tracker"]
    summary = llm_tracker.summary()
    money_cost = summary["total_cost_usd"]
    input_tokens = summary["input_tokens"]
    output_tokens = summary["output_tokens"]
    completion_time = summary["completion_time_sec"]
    task_name = state["task_name"]
    profiling = state["data_profiling"]

    eval_result_path = os.path.join(state["res_path"], get_config("react.eval_result_filename"))
    summary_lines = [
        f"task_name: {task_name}",
        f"Score: {state.get('score', 0.0):.3f}",
        f"input_tokens: {input_tokens}",
        f"output_tokens: {output_tokens}",
        f"completion_time: {completion_time:.3f}",
        f"execution_time: {state.get('execution_time', 0):.3f}",
        f"Money Cost: {money_cost:.3f}",
        "",
        f"generated_attempts: {state.get('attempts', 0)}",
        f"debug_total_attempts: {state.get('debug_total_attempts', 0)}",
        f"script_generated_total: {state.get('script_generated_total', 0)}",
        f"script_runnable_total: {state.get('script_runnable_total', 0)}",
        "",
    ]
    data_profiling_path = os.path.join(state["res_path"], "data_profiling.json")
    with open(data_profiling_path, "w", encoding="utf-8") as f:
        json.dump(profiling, f, ensure_ascii=False, indent=2)
    error_logs = state.get("error_logs", [])
    if error_logs:
        summary_lines.append("Error Logs:")
        summary_lines.extend(error_logs)
    content = "\n".join(summary_lines) + "\n"
    with open(eval_result_path, "w", encoding="utf-8") as f:
        f.write(content)


__all__ = [
    'parse_react_output',
    'build_observation_payload',
    'observation_to_message',
    'truncate_for_log',
    'extract_python_code_block',
    'write_code_file',
    '_write_eval_result',
]
