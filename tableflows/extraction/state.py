from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from tableagent.state import MainRequest, MainState


@dataclass
class ExtractionRequest(MainRequest):
    """取数工作流请求对象。"""

    datasource_specs: List[Dict[str, Any]] = field(default_factory=list)
    output_mode: str = "qa"
    data_format: str = "json"
    execution_strategy: str = "auto"
    sqlbot_repo_path: str = ""
    sqlbot_python_executable: str = ""
    disable_bootstrap: bool = True
    disable_learning: bool = True


@dataclass
class ExtractionState(MainState):
    """取数工作流状态对象。"""

    request: ExtractionRequest = field(default_factory=ExtractionRequest)
    task_objective: str = field(default="")
    datasource_specs: List[Dict[str, Any]] = field(default_factory=list)
    datasource_summary: str = field(default="")
    primary_datasource_id: int = field(default=1)
    selected_datasource_ids: List[int] = field(default_factory=list)

    output_mode: str = field(default="qa")
    data_format: str = field(default="json")
    execution_strategy: str = field(default="auto")
    intent_reason: str = field(default="")

    res_path: str = field(default="")
    query_result_data: Optional[Dict[str, Any]] = None
    export_data: Optional[Dict[str, Any]] = None
    final_answer: str = field(default="")
    summary: str = field(default="")

    sql_history: List[Dict[str, Any]] = field(default_factory=list)
    last_sql: str = field(default="")
    materialized_file_paths: List[str] = field(default_factory=list)
    bridge_metadata: Dict[str, Any] = field(default_factory=dict)
    execution_path: str = field(default="")

    success: bool = field(default=False)
    score: float = field(default=0.0)
    valid: bool = field(default=False)
    score_func_path: str = field(default="")
    score_rule: str = field(default="")
    error: str = field(default="")
    error_logs: List[str] = field(default_factory=list)
    execution_time: float = field(default=0.0)
