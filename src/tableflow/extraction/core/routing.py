from __future__ import annotations

from typing import Any, Dict

from tableflow.extraction.core.router_agent import RouterAgent
from tableflow.extraction.core.state import InternalAgentState


def route_query(state: InternalAgentState) -> Dict[str, Any]:
    router = RouterAgent()
    decision = router.route(
        question=state["question"],
        datasource_count=len(state.get("datasource_specs", [])),
    )
    result = decision.to_dict()
    result["datasource_count"] = len(state.get("datasource_specs", []))
    return result

