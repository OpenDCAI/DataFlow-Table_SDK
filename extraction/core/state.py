from __future__ import annotations

from enum import Enum
from typing import Any, Dict, List, Optional, TypedDict


class OutputMode(str, Enum):
    QA = "qa"
    DATA = "data"


class DataFormat(str, Enum):
    JSON = "json"
    MARKDOWN = "markdown"
    CSV = "csv"
    DICT = "dict"


class InternalAgentState(TypedDict):
    question: str
    datasource_specs: List[Dict[str, Any]]
    schema_text: str
    schema_context: Dict[str, Any]
    analysis_plan: Dict[str, Any]
    output_mode: str
    data_format: str
    cache_key: str
    routing_decision: Dict[str, Any]
    retrieval_context: Dict[str, Any]
    llm_usage_history: List[Dict[str, Any]]

    sql_history: List[Dict[str, Any]]
    candidate_sql: Optional[str]
    last_sql: Optional[str]
    last_sql_error: Optional[str]

    error_count: int
    max_retries: int
    error: Optional[str]
    error_type: Optional[str]
    validation_error: Optional[str]

    query_result_data: Optional[Dict[str, Any]]
    export_data: Optional[Dict[str, Any]]
    final_answer: Optional[str]

