"""
DataAnalysisSkill - Data Analysis and Visualization Skill Package

Wraps all functions from analysis/utils/visualization.py as a Skill
and registers it to the SkillRegistry.
Agents declare dependency via self.skills = ["data_analysis_vis"].

Architecture:
    Skill (container) → ToolManager.register_skill() → Agent tool set
    Agent declares: self.skills = ["data_analysis_vis"]
    BaseAgent.get_post_tools() checks self.skills and loads from SkillRegistry.
"""

from typing import List, Any, Dict, Union
import pandas as pd

from langchain_core.tools import tool
from tableagent.skills import Skill, get_skill_registry

# =============================================================================
# Tool Definitions (wrapping visualization.py functions)
# =============================================================================


@tool
def setup() -> str:
    """
    Set up Chinese font for matplotlib.
    Must be called before any plotting code to ensure Chinese characters render correctly.
    Returns the font path used, or None if no suitable font found.
    """
    from tableflows.analysis.utils import visualization
    return visualization.setup()


@tool
def save_json(data: Dict[str, Any], fname: str) -> str:
    """
    Save data to a JSON file with support for numpy/pandas types.
    Handles automatic serialization of numpy arrays, pandas Series, etc.

    Args:
        data: Dictionary to save
        fname: Output file path

    Returns:
        Path to the saved file
    """
    from tableflows.analysis.utils import visualization
    return visualization.save_json(data, fname)


@tool
def plot_countplot(
    df: pd.DataFrame,
    x: str,
    hue: str = None,
    output_path: str = "countplot.jpg",
    title: str = "",
    xlabel: str = "",
    ylabel: str = "Count",
) -> str:
    """
    Draw a count plot (bar chart) from a DataFrame column.

    Args:
        df: Input DataFrame
        x: Column name for x-axis (categorical)
        hue: Optional column for color grouping
        output_path: Path to save the figure
        title: Plot title
        xlabel: X-axis label
        ylabel: Y-axis label

    Returns:
        Path to the saved figure
    """
    from tableflows.analysis.utils import visualization
    visualization.setup()
    return visualization.plot_countplot(df, x, hue, output_path, title, xlabel, ylabel)


@tool
def plot_lines(
    x_data: List[Any],
    y_data: List[Any],
    output_path: str = "lineplot.jpg",
    title: str = "",
    xlabel: str = "",
    ylabel: str = "",
    labels: List[str] = None,
) -> str:
    """
    Draw a line plot.

    Args:
        x_data: X-axis values (list or single column data)
        y_data: Y-axis values (list or multiple columns as nested list)
        output_path: Path to save the figure
        title: Plot title
        xlabel: X-axis label
        ylabel: Y-axis label
        labels: Legend labels for multiple lines

    Returns:
        Path to the saved figure
    """
    from tableflows.analysis.utils import visualization
    visualization.setup()
    return visualization.plot_lines(x_data, y_data, output_path, title, xlabel, ylabel, labels)


@tool
def generate_wordcloud(
    text: str,
    output_path: str = "wordcloud.jpg",
    width: int = 800,
    height: int = 400,
    background_color: str = "white",
    colormap: str = "viridis",
) -> str:
    """
    Generate a word cloud image from text.

    Args:
        text: Input text (will be tokenized)
        output_path: Path to save the figure
        width: Image width in pixels
        height: Image height in pixels
        background_color: Background color
        colormap: Matplotlib colormap name

    Returns:
        Path to the saved figure
    """
    from tableflows.analysis.utils import visualization
    visualization.setup()
    return visualization.generate_wordcloud(text, output_path, width, height, background_color, colormap)


@tool
def linear_regression(
    x: List[float],
    y: List[float],
) -> Dict[str, float]:
    """
    Perform linear regression on x and y data.

    Args:
        x: X values (list of floats)
        y: Y values (list of floats)

    Returns:
        Dict with keys: slope, intercept, r_squared
    """
    from tableflows.analysis.utils import visualization
    return visualization.linear_regression(x, y)


@tool
def fix_fnames(output_folder: str) -> List[str]:
    """
    Rename and organize plot/stat/x_axis/y_axis files in the output folder.
    Standardizes naming for benchmark evaluation.

    Args:
        output_folder: Directory containing generated files

    Returns:
        List of renamed file paths
    """
    from tableflows.analysis.utils import visualization
    return visualization.fix_fnames(output_folder)


@tool
def safe_datetime_parse(
    df: pd.DataFrame,
    column: str,
    errors: str = "coerce",
) -> List[Any]:
    """
    Safely parse a DataFrame column as datetime.

    Args:
        df: Input DataFrame
        column: Column name to parse
        errors: 'coerce' (invalid → NaT), 'ignore' (keep original), 'raise'

    Returns:
        List of parsed datetime values
    """
    from tableflows.analysis.utils import visualization
    return visualization.safe_datetime_parse(df, column, errors)


@tool
def safe_numeric_convert(
    df: pd.DataFrame,
    column: str,
    errors: str = "coerce",
) -> List[Any]:
    """
    Safely convert a DataFrame column to numeric type.

    Args:
        df: Input DataFrame
        column: Column name to convert
        errors: 'coerce' (invalid → NaN), 'ignore' (keep original), 'raise'

    Returns:
        List of converted numeric values
    """
    from tableflows.analysis.utils import visualization
    return visualization.safe_numeric_convert(df, column, errors)


@tool
def validate_columns(
    df: pd.DataFrame,
    required_columns: List[str],
) -> Dict[str, bool]:
    """
    Validate that a DataFrame contains all required columns.

    Args:
        df: Input DataFrame
        required_columns: List of column names that must be present

    Returns:
        Dict mapping column name → whether it exists
    """
    from tableflows.analysis.utils import visualization
    return visualization.validate_columns(df, required_columns)


@tool
def handle_empty_dataframe(
    df: pd.DataFrame,
    fallback_value: Any = None,
) -> Union[pd.DataFrame, Any]:
    """
    Handle empty DataFrame gracefully. Returns the DataFrame itself if non-empty,
    otherwise returns the fallback value.

    Args:
        df: Input DataFrame to check
        fallback_value: Value to return if DataFrame is empty

    Returns:
        Original DataFrame or fallback value
    """
    from tableflows.analysis.utils import visualization
    return visualization.handle_empty_dataframe(df, fallback_value)


# =============================================================================
# Build DataAnalysisSkill
# =============================================================================

data_analysis_skill = Skill(
    name="data_analysis_vis",
    description=(
        "Data analysis and visualization skill package: provides data plotting "
        "(countplot/lineplot/wordcloud), JSON saving (with numpy/pandas type support), "
        "regression analysis, safe type conversion, file naming, and column validation. "
        "All plotting functions support Chinese character rendering."
    ),
    tools=[
        setup,
        save_json,
        plot_countplot,
        plot_lines,
        generate_wordcloud,
        linear_regression,
        fix_fnames,
        safe_datetime_parse,
        safe_numeric_convert,
        validate_columns,
        handle_empty_dataframe,
    ],
    system_prompt=(
        "You are a professional data analysis assistant. You can use the "
        "data_analysis_vis tool package to help users complete data analysis tasks. "
        "All tools are pre-registered."
    ),
    user_prompt_template="{input}",
)


# =============================================================================
# Register to SkillRegistry (auto-register on module import)
# =============================================================================

_registry = get_skill_registry()
_registry.register(data_analysis_skill)
