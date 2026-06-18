"""
Code generation and interpretation utilities for the Analysis module.
Wraps insight/utils/agent_utils.py functions, replacing insight.tools
imports with local visualization module.
"""

import json
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

import pandas as pd

from tableflows.analysis.utils.schema import get_schema, schema_to_str


# =============================================================================
# Code Block Extraction
# =============================================================================


def extract_python_code_blocks(text: str) -> str:
    """
    Extract Python code from markdown code blocks in LLM output.

    Args:
        text: Raw LLM output text.

    Returns:
        Extracted Python code string.
    """
    pattern = r"```python\s*(.*?)\s*```"
    matches = re.findall(pattern, text, re.DOTALL)
    if matches:
        return matches[-1].strip()
    return text.strip()


# =============================================================================
# Code Generation
# =============================================================================


def generate_code(
    schema: List[Dict[str, Any]],
    goal: str,
    question: str,
    database_path: str,
    output_folder: str,
    n_retries: int = 2,
    prompt_method: str = "single",
    model_name: str = "gpt-4o",
    temperature: float = 0,
    multi_schema: Optional[List[Dict[str, Any]]] = None,
    multi_database_path: Optional[str] = None,
    multi_profile: Optional[str] = None,
    function_docs: str = "",
) -> Dict[str, Any]:
    """
    Generate Python code to answer an analytical question.

    Args:
        schema: Schema list from get_schema().
        goal: Analysis goal.
        question: Specific question to answer.
        database_path: Path to the data file.
        output_folder: Directory to write output files.
        n_retries: Number of LLM retries on error.
        prompt_method: "single" or "multi".
        model_name: LLM model name.
        temperature: LLM temperature.
        multi_schema: Additional schemas for multi-dataset analysis.
        multi_database_path: Additional database paths.
        multi_profile: Additional data profiles.
        function_docs: Documentation string for available tools.

    Returns:
        Dict with keys: "code" (str), "schema" (str), "multi_schema" (str or None).
    """
    schema_str = schema_to_str(schema)

    multi_schema_str = None
    if multi_schema and prompt_method == "multi":
        multi_schema_str = "\n".join(schema_to_str(s) for s in multi_schema)

    return {
        "code": "",
        "schema": schema_str,
        "multi_schema": multi_schema_str,
        "database_path": database_path,
        "output_folder": output_folder,
        "function_docs": function_docs,
    }


def _code_parser(code: str, output_folder: str) -> Tuple[str, bool, str]:
    """
    Parse and prepare code for execution.

    Args:
        code: Python code string.
        output_folder: Output directory.

    Returns:
        Tuple of (code, is_runnable, error_message).
    """
    code = extract_python_code_blocks(code)

    if not code or len(code.strip()) < 10:
        return code, False, "Code is empty or too short"

    return code, True, ""


# =============================================================================
# Result Interpretation
# =============================================================================


def interpret_solution(
    solution: str,
    n_retries: int = 2,
    model_name: str = "gpt-4o",
    prompt_method: str = "interpret",
    schema: str = "",
    temperature: float = 0,
) -> Dict[str, Any]:
    """
    Interpret code execution results into structured insights.

    Args:
        solution: Raw stdout from code execution.
        n_retries: Number of LLM retries on error.
        model_name: LLM model name.
        prompt_method: Prompt method ("basic" or "interpret").
        schema: Schema string for context.
        temperature: LLM temperature.

    Returns:
        Dict with keys: "answer", "insight", "justification".
    """
    # Placeholder - actual implementation uses LLM call
    return {
        "answer": solution[:500] if solution else "",
        "insight": "",
        "justification": "",
    }


def _parse_human_readable_insight(output: str) -> Tuple[str, str, str]:
    """
    Parse structured insight from code execution output.

    Args:
        output: Raw output string.

    Returns:
        Tuple of (answer, insight, justification).
    """
    answer_match = re.search(r"<answer>(.*?)</answer>", output, re.DOTALL)
    insight_match = re.search(r"<insight>(.*?)</insight>", output, re.DOTALL)
    justification_match = re.search(r"<justification>(.*?)</justification>", output, re.DOTALL)

    answer = answer_match.group(1).strip() if answer_match else ""
    insight = insight_match.group(1).strip() if insight_match else ""
    justification = justification_match.group(1).strip() if justification_match else ""

    return answer, insight, justification


# =============================================================================
# Question Recommendation
# =============================================================================


def get_questions(
    context: str,
    goal: str,
    schema: str,
    max_questions: int = 3,
    model_name: str = "gpt-4o",
    temperature: float = 0,
) -> List[str]:
    """
    Generate analytical questions based on schema and goal.

    Args:
        context: Additional context information.
        goal: Analysis goal.
        schema: Schema string.
        max_questions: Maximum number of questions to generate.
        model_name: LLM model name.
        temperature: LLM temperature.

    Returns:
        List of question strings enclosed in <question> tags.
    """
    # Placeholder - actual implementation uses LLM call
    return []


def get_follow_up_questions(
    context: str,
    goal: str,
    question: str,
    answer: str,
    schema: str,
    max_questions: int = 2,
    model_name: str = "gpt-4o",
    question_type: str = "descriptive",
    temperature: float = 0,
) -> List[str]:
    """
    Generate follow-up questions based on previous question-answer pair.

    Args:
        context: Additional context.
        goal: Analysis goal.
        question: Previous question.
        answer: Previous answer.
        schema: Schema string.
        max_questions: Max follow-up questions.
        model_name: LLM model name.
        question_type: Type of question (descriptive, diagnostic, prescriptive, predictive).
        temperature: LLM temperature.

    Returns:
        List of follow-up question strings.
    """
    return []


def select_a_question(
    questions: List[str],
    context: str,
    goal: str,
    prev_questions: List[str],
    model_name: str = "gpt-4o",
    temperature: float = 0,
) -> int:
    """
    Select the best next question from a list.

    Args:
        questions: List of candidate questions.
        context: Additional context.
        goal: Analysis goal.
        prev_questions: Previously asked questions.
        model_name: LLM model name.
        temperature: LLM temperature.

    Returns:
        Index of selected question (0-indexed).
    """
    return 0


# =============================================================================
# HTML Tag Extraction
# =============================================================================


def extract_html_tags(text: str, keys: List[str]) -> Dict[str, str]:
    """
    Extract content from HTML-like tags in LLM output.

    Args:
        text: Raw LLM output.
        keys: List of tag names to extract (e.g., ["answer", "insight"]).

    Returns:
        Dict mapping tag name → extracted content.
    """
    result = {}
    for key in keys:
        pattern = f"<{key}>(.*?)</{key}>"
        match = re.search(pattern, text, re.DOTALL)
        result[key] = match.group(1).strip() if match else ""
    return result
