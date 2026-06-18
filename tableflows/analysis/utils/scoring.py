"""
Hybrid scoring functions for multi-dataset analysis.
Calculates objective, semantic, and LLM scores for each DataSourceAgent.
"""

from typing import Any, Dict, List

from tableflows.analysis.utils.config import SCORING_WEIGHTS, PRIORITY_THRESHOLDS


def calculate_objective_score(agent_data: Dict[str, Any]) -> float:
    """
    Calculate objective score based on data quality metrics.

    Factors:
    - Data richness (rows, columns, data types)
    - Missing value rate
    - Time dimension presence

    Args:
        agent_data: Dict with keys like "row_count", "col_count",
                    "missing_rate", "has_time_dim", etc.

    Returns:
        Score between 0.0 and 1.0.
    """
    score = 0.0

    # Data richness (0~0.4)
    row_count = agent_data.get("row_count", 0)
    col_count = agent_data.get("col_count", 0)

    richness = min(0.2, row_count / 10000 * 0.2)  # cap at 0.2 for rows
    richness += min(0.2, col_count / 50 * 0.2)  # cap at 0.2 for cols
    score += richness

    # Data completeness (0~0.4)
    missing_rate = agent_data.get("missing_rate", 0.0)
    completeness = max(0.0, 0.4 * (1 - missing_rate))
    score += completeness

    # Time dimension presence (0~0.2)
    if agent_data.get("has_time_dim", False):
        score += 0.2

    return min(1.0, max(0.0, score))


def calculate_semantic_relevance(schema: str, global_goal: str) -> float:
    """
    Calculate semantic relevance score by keyword matching.

    Args:
        schema: Schema string (column names, types, etc.)
        global_goal: The analysis goal string.

    Returns:
        Score between 0.0 and 1.0.
    """
    if not schema or not global_goal:
        return 0.0

    schema_lower = schema.lower()
    goal_lower = global_goal.lower()

    # Extract keywords from goal
    goal_words = set(goal_lower.replace(",", " ").replace(".", " ").split())
    goal_words = {w for w in goal_words if len(w) > 2}  # filter short words

    # Count matches in schema
    matches = sum(1 for word in goal_words if word in schema_lower)
    if not goal_words:
        return 0.5  # neutral

    relevance = matches / len(goal_words)
    return min(1.0, relevance)


def calculate_hybrid_score(
    agent_data: Dict[str, Any],
    schema: str,
    global_goal: str,
    llm_score: float = 0.5,
) -> float:
    """
    Calculate hybrid score by weighted combination of three scores.

    Args:
        agent_data: Data quality metrics for objective score.
        schema: Schema string for semantic score.
        global_goal: Analysis goal for semantic score.
        llm_score: LLM evaluation score (0.0~1.0).

    Returns:
        Final weighted score between 0.0 and 1.0.
    """
    weights = SCORING_WEIGHTS

    obj_score = calculate_objective_score(agent_data)
    sem_score = calculate_semantic_relevance(schema, global_goal)

    hybrid = (
        obj_score * weights["objective"]
        + sem_score * weights["semantic"]
        + llm_score * weights["llm"]
    )

    return min(1.0, max(0.0, hybrid))


def classify_priority(hybrid_score: float) -> str:
    """
    Classify agent priority based on hybrid score.

    Args:
        hybrid_score: Score between 0.0 and 1.0.

    Returns:
        "High", "Medium", or "Low".
    """
    thresholds = PRIORITY_THRESHOLDS

    if hybrid_score >= thresholds["high"]:
        return "High"
    elif hybrid_score >= thresholds["medium"]:
        return "Medium"
    else:
        return "Low"
