#!/usr/bin/env -S python -u
"""
Table processing specific utilities

This module contains utilities specific to table processing workflows.
Common utilities like robust_parse_json and safe_exec_code are now in tableagent
"""
from pathlib import Path
import os
from typing import Union, List, Dict, Any, Optional
import re
import shutil
import json
import yaml
import numpy as np

from tableagent.utils import robust_parse_json
from tableagent.code_executor import safe_exec_code
from tableflows.processing.utils.constants import MODEL_RATES
from tableagent.logger import get_logger

log = get_logger(__name__)


def find_csv_or_path_in_subdir(root_dir: str, target_subdir_name: None) -> List[Path]:
    root = Path(root_dir)
    csv_files = []

    for child_dir in root.iterdir():
        if child_dir.is_dir():
            if not target_subdir_name:
                return child_dir / 'eval.py', child_dir, 'task_meta.json'
            target_dir = child_dir / target_subdir_name
            if target_dir.exists() and target_dir.is_dir():
                for csv_file in target_dir.glob("*.csv"):
                    csv_files.append(csv_file)
    return csv_files


def get_paths(base_dir: str) -> tuple[str, str]:
    if not os.path.exists(base_dir):
        os.makedirs(base_dir)
    code_path = os.path.join(base_dir, 'generated_code.py')
    processed_table_path = os.path.join(base_dir, "results")
    if not os.path.exists(processed_table_path):
        os.makedirs(processed_table_path)
    return code_path, processed_table_path


def _tokenize_text(text: str) -> set[str]:
    return {token for token in re.findall(r"\w+", (text or "").lower()) if token}


def _lexical_similarity(query: str, candidate: str) -> float:
    query_tokens = _tokenize_text(query)
    candidate_tokens = _tokenize_text(candidate)
    if not query_tokens or not candidate_tokens:
        return 0.0

    overlap = len(query_tokens & candidate_tokens)
    union = len(query_tokens | candidate_tokens)
    return overlap / union if union else 0.0


def _semantic_similarity_scores(
    descriptions: List[str],
    user_input: str,
) -> Optional[List[float]]:
    model_path = os.getenv("TABLEFLOW_OPERATOR_EMBED_MODEL", "").strip()
    if not model_path:
        return None

    device = os.getenv("TABLEFLOW_OPERATOR_EMBED_DEVICE", "cpu").strip() or "cpu"

    try:
        from sentence_transformers import SentenceTransformer
    except Exception as exc:
        log.warning(f"sentence-transformers 不可用，回退到关键词匹配: {exc}")
        return None

    try:
        model = SentenceTransformer(model_path, device=device)
        query_embedding = model.encode(user_input)
        description_embeddings = model.encode(descriptions)

        query_norm = query_embedding / np.linalg.norm(query_embedding)
        description_norm = description_embeddings / np.linalg.norm(
            description_embeddings, axis=1, keepdims=True
        )
        return np.dot(description_norm, query_norm).tolist()
    except Exception as exc:
        log.warning(f"语义检索初始化失败，回退到关键词匹配: {exc}")
        return None


def retrive_operators(json_path: str, task_type: str, user_input: str) -> list:
    if not json_path or not os.path.exists(json_path):
        u_logger = get_logger()
        u_logger.warning(f"算子库路径无效或不存在: {json_path}，跳过 RAG 检索")
        return []

    with open(json_path, "r", encoding="utf-8") as f:
        json_data = json.load(f)

    task_type_1, task_type_2 = task_type.split('-')
    candidates = json_data.get(task_type_1, {}).get(task_type_2, [])
    descriptions = [member.get("description", "") for member in candidates]
    if not descriptions:
        return []

    similarities = _semantic_similarity_scores(descriptions, user_input)
    if similarities is None:
        similarities = [_lexical_similarity(user_input, description) for description in descriptions]

    top_2_indices = np.argsort(similarities)[-2:][::-1]
    top_2_indices = [i for i in top_2_indices if similarities[i] > 0]
    if not top_2_indices:
        log.info(
            "未找到匹配的 operator，当前最高相似度为: {:.4f}".format(
                max(similarities) if similarities else 0.0
            )
        )
        return []

    return [candidates[i] for i in top_2_indices]


def calculate_money(model_name, input_tokens, output_tokens):
    rates = MODEL_RATES.get(model_name)
    if not rates:
        raise ValueError(f"未知模型名称: {model_name}") 
    model_rate = rates["模型倍率"]
    completion_rate = rates["补全倍率"]
    group_rate = rates["分组倍率"]
    cost = group_rate * model_rate * (input_tokens + output_tokens * completion_rate) / 500000
    return cost


def extract_eval_score(stdout_str):
    u_logger = get_logger()
    u_logger.info("开始匹配eval_score")
    u_logger.debug(f"stdout内容：{stdout_str}")
    match = re.search(r"[\"']eval_score[\"']\s*:\s*[\"']([^\"']*)[\"']", stdout_str)
    u_logger.info("完成匹配eval_score")
    if match:
        score_str = match.group(1)
        try:
            return float(score_str)
        except ValueError:
            pass
    match2 = re.search(r'\{\s*"eval_score"\s*:\s*([0-9]*\.?[0-9]+)\s*\}', stdout_str)
    if match2:
        try:
            return float(match2.group(1))
        except ValueError:
            pass
    u_logger.error("未能提取eval_score")
    raise ValueError("Failed to extract eval_score from stdout")


__all__ = [
    'robust_parse_json',
    'safe_exec_code',
    'find_csv_or_path_in_subdir',
    'get_paths',
    'retrive_operators',
    'calculate_money',
    'extract_eval_score',
]
