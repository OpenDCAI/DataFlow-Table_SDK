"""
Data visualization and utility tools for the Analysis module.
This module contains all functions that will be wrapped as LangChain Tools
and registered to the DataAnalysisSkill.

Key design: All functions are self-contained and do not depend on
openai or other external APIs - only pandas/numpy/matplotlib/sklearn/wordcloud.
"""

import json
import os
import warnings
from copy import deepcopy
from functools import wraps
from typing import Any, Callable, Dict, List, Optional, Union

import matplotlib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import seaborn as sns

try:
    from wordcloud import WordCloud
except ImportError:
    WordCloud = None

# =============================================================================
# Font Setup
# =============================================================================


def setup() -> str:
    """
    Set up Chinese font for matplotlib to ensure proper display of Chinese characters.
    Tries multiple font options in order of preference.

    Returns:
        The font name used, or a fallback message.
    """
    font_paths = [
        os.path.join(os.path.dirname(__file__), "simhei.ttf"),
            ]

    font_options = [
        "Noto Sans CJK SC",
        "Noto Sans CJK TC",
        "SimHei",
        "Microsoft YaHei",
        "Droid Sans Fallback",
        "WenQuanYi Micro Hei",
        "WenQuanYi Zen Hei",
    ]

    for font_path in font_paths:
        if os.path.exists(font_path):
            try:
                matplotlib.font_manager.fontManager.addfont(font_path)
                font_prop = matplotlib.font_manager.FontProperties(fname=font_path)
                font_name = font_prop.get_name()
                plt.rcParams["font.sans-serif"] = [font_name] + plt.rcParams["font.sans-serif"]
                plt.rcParams["axes.unicode_minus"] = False
                plt.close(plt.figure(figsize=(1, 1)))
                return font_name
            except Exception:
                continue

    for font_name in font_options:
        try:
            plt.rcParams["font.sans-serif"] = [font_name] + plt.rcParams["font.sans-serif"]
            plt.rcParams["axes.unicode_minus"] = False
            plt.close(plt.figure(figsize=(1, 1)))
            return font_name
        except Exception:
            continue

    plt.rcParams["axes.unicode_minus"] = False
    return "DejaVu Sans (fallback)"


# =============================================================================
# JSON Utilities
# =============================================================================


class CustomJSONEncoder(json.JSONEncoder):
    """Custom JSON encoder handling numpy/pandas types."""

    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            return float(obj)
        if isinstance(obj, np.ndarray):
            return obj.tolist()
        if isinstance(obj, pd.Timestamp):
            return obj.isoformat()
        if isinstance(obj, pd.Series):
            return obj.tolist()
        if isinstance(obj, set):
            return list(obj)
        return super().default(obj)


def _validate_keys(parent: dict) -> dict:
    """Recursively ensure all dict keys are strings."""
    duplicate = deepcopy(parent)
    for k, v in duplicate.items():
        if isinstance(v, dict):
            parent[k] = _validate_keys(v)
        if not isinstance(k, str):
            parent[str(k)] = parent.pop(k)
    return parent


def save_json(data: Dict[str, Any], fname: str) -> str:
    """
    Save data to a JSON file with support for numpy/pandas types.

    Args:
        data: Dictionary to save. Must have keys: "name", "description", "value".
        fname: Output file path (or base type: "stat", "x_axis", "y_axis").

    Returns:
        Path to the saved file.
    """
    ftype = os.path.basename(fname).lower()
    for key in ["stat", "x_axis", "y_axis"]:
        if key in ftype:
            ftype = key
            break
    else:
        ftype = "stat"

    data = _validate_keys(dict(data))

    output_dir = os.path.dirname(fname) or "."
    os.makedirs(output_dir, exist_ok=True)
    out_path = os.path.join(output_dir, f"{ftype}.json")

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=4, cls=CustomJSONEncoder, ensure_ascii=False)

    return out_path


# =============================================================================
# Plotting Functions
# =============================================================================


def plot_countplot(
    df: pd.DataFrame,
    x: str,
    hue: str = None,
    output_path: str = "plot.jpg",
    title: str = "",
    xlabel: str = "",
    ylabel: str = "Count",
) -> str:
    """
    Draw a count plot (bar chart) from a DataFrame column.

    Args:
        df: Input DataFrame.
        x: Column name for x-axis (categorical).
        hue: Optional column for color grouping.
        output_path: Path to save the figure.
        title: Plot title.
        xlabel: X-axis label.
        ylabel: Y-axis label.

    Returns:
        Path to the saved figure.
    """
    setup()
    fig, ax = plt.subplots(figsize=(10, 6))
    sns.countplot(data=df, x=x, hue=hue, ax=ax)
    if title:
        ax.set_title(title)
    if xlabel:
        ax.set_xlabel(xlabel)
    if ylabel:
        ax.set_ylabel(ylabel)
    plt.tight_layout()

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    plt.savefig(output_path, dpi=150)
    plt.close()
    return output_path


def plot_lines(
    x_data: Union[List[Any], pd.DataFrame],
    y_data: Union[List[Any], List[List[Any]]],
    output_path: str = "plot.jpg",
    title: str = "",
    xlabel: str = "",
    ylabel: str = "",
    labels: List[str] = None,
) -> str:
    """
    Draw a line plot.

    Args:
        x_data: X-axis values (list or DataFrame).
        y_data: Y-axis values (list, nested list, or DataFrame columns).
        output_path: Path to save the figure.
        title: Plot title.
        xlabel: X-axis label.
        ylabel: Y-axis label.
        labels: Legend labels for multiple lines.

    Returns:
        Path to the saved figure.
    """
    setup()
    fig, ax = plt.subplots(figsize=(10, 6))

    if isinstance(x_data, pd.DataFrame):
        x_df = x_data
    else:
        if isinstance(y_data[0], list):
            x_df = pd.DataFrame({"x": x_data})
        else:
            x_df = pd.DataFrame({"x": x_data, "y": y_data})
            ax.plot(x_df["x"], x_df["y"], marker="o")
            if title:
                ax.set_title(title)
            if xlabel:
                ax.set_xlabel(xlabel)
            if ylabel:
                ax.set_ylabel(ylabel)
            os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
            plt.savefig(output_path, dpi=150)
            plt.close()
            return output_path

    if isinstance(y_data, list) and y_data and isinstance(y_data[0], list):
        for i, y_col in enumerate(y_data):
            label = (labels[i] if labels and i < len(labels) else f"Series {i+1}")
            y_df = pd.DataFrame({"x": x_data if not isinstance(x_data, pd.DataFrame) else x_data.iloc[:, 0], "y": y_col})
            ax.plot(y_df["x"], y_df["y"], marker="o", label=label)
    elif isinstance(y_data, list) and len(y_data) > 0 and isinstance(y_data[0], (int, float, str)):
        ax.plot(x_data if not isinstance(x_data, pd.DataFrame) else range(len(x_data)), y_data, marker="o")
    elif isinstance(y_data, pd.DataFrame):
        for col in y_data.columns:
            label = col if not labels or col not in labels else labels[list(y_data.columns).index(col)]
            ax.plot(y_data.index if y_data.index.size else range(len(y_data)), y_data[col], marker="o", label=label)

    if labels:
        ax.legend()
    if title:
        ax.set_title(title)
    if xlabel:
        ax.set_xlabel(xlabel)
    if ylabel:
        ax.set_ylabel(ylabel)
    plt.tight_layout()

    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    plt.savefig(output_path, dpi=150)
    plt.close()
    return output_path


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
        text: Input text (will be tokenized).
        output_path: Path to save the figure.
        width: Image width in pixels.
        height: Image height in pixels.
        background_color: Background color.
        colormap: Matplotlib colormap name.

    Returns:
        Path to the saved figure.
    """
    if WordCloud is None:
        raise ImportError("wordcloud package not installed: pip install wordcloud")

    setup()
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)

    wc = WordCloud(
        width=width,
        height=height,
        background_color=background_color,
        colormap=colormap,
        max_words=200,
    ).generate(text)

    plt.figure(figsize=(width / 100, height / 100))
    plt.imshow(wc, interpolation="bilinear")
    plt.axis("off")
    plt.tight_layout(pad=0)
    plt.savefig(output_path, dpi=150)
    plt.close()
    return output_path


# =============================================================================
# Regression
# =============================================================================


def linear_regression(x: List[float], y: List[float]) -> Dict[str, float]:
    """
    Perform linear regression on x and y data.

    Args:
        x: X values (list of floats).
        y: Y values (list of floats).

    Returns:
        Dict with keys: slope, intercept, r_squared.
    """
    from sklearn.linear_model import LinearRegression

    X_arr = np.array(x).reshape(-1, 1)
    y_arr = np.array(y)

    model = LinearRegression()
    model.fit(X_arr, y_arr)
    r2 = model.score(X_arr, y_arr)

    return {
        "slope": float(model.coef_[0]),
        "intercept": float(model.intercept_),
        "r_squared": float(r2),
    }


# =============================================================================
# File Utilities
# =============================================================================


def fix_fnames(output_folder: str) -> List[str]:
    """
    Rename and organize plot/stat/x_axis/y_axis files in the output folder.
    Standardizes naming for benchmark evaluation.

    Args:
        output_folder: Directory containing generated files.

    Returns:
        List of renamed file paths.
    """
    renamed = []
    os.makedirs(output_folder, exist_ok=True)
    original_cwd = os.getcwd()

    try:
        os.chdir(output_folder)

        for pattern, target in [
            ("plot", "plot.jpg"),
            ("stat", "stat.json"),
            ("x_axis", "x_axis.json"),
            ("y_axis", "y_axis.json"),
        ]:
            candidates = [f for f in os.listdir(".") if f.startswith(pattern) and f != target]
            if candidates:
                target_path = os.path.abspath(target)
                os.rename(candidates[0], target_path)
                renamed.append(target_path)

    finally:
        os.chdir(original_cwd)

    return renamed


# =============================================================================
# Robust Data Conversion Utilities
# =============================================================================


def safe_datetime_parse(
    df: pd.DataFrame,
    column: str,
    errors: str = "coerce",
) -> List[Any]:
    """
    Safely parse a DataFrame column as datetime.

    Args:
        df: Input DataFrame.
        column: Column name to parse.
        errors: 'coerce' (invalid → NaT), 'ignore' (keep original), 'raise'.

    Returns:
        List of parsed datetime values.
    """
    if column not in df.columns:
        return []

    series = df[column]
    if series.empty:
        return []

    default_formats = [
        "%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%d/%m/%Y",
        "%m-%d-%Y", "%m/%d/%Y", "%Y-%m-%d %H:%M:%S",
        "%Y/%m/%d %H:%M:%S", "%d-%m-%Y %H:%M:%S",
        "%Y%m%d", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ",
    ]

    try:
        result = pd.to_datetime(series, errors=errors, infer_datetime_format=True)
        if result.notna().any():
            return result.tolist()
    except Exception:
        pass

    for fmt in default_formats:
        try:
            result = pd.to_datetime(series, format=fmt, errors="coerce")
            if result.notna().sum() > len(series) * 0.5:
                return result.tolist()
        except Exception:
            continue

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return pd.to_datetime(series, errors=errors).tolist()


def safe_numeric_convert(
    df: pd.DataFrame,
    column: str,
    errors: str = "coerce",
) -> List[Any]:
    """
    Safely convert a DataFrame column to numeric type.

    Args:
        df: Input DataFrame.
        column: Column name to convert.
        errors: 'coerce' (invalid → NaN), 'ignore' (keep original), 'raise'.

    Returns:
        List of converted numeric values.
    """
    if column not in df.columns:
        return []

    result = df[column].copy().astype(str)

    result = result.str.replace(r"[$€£¥₹]", "", regex=True)
    result = result.str.replace(",", "", regex=False)
    result = result.str.replace("%", "", regex=False)
    result = result.str.strip()
    null_reps = ["", "nan", "NaN", "null", "NULL", "None", "N/A", "n/a", "-", "--"]
    result = result.replace(null_reps, np.nan)

    converted = pd.to_numeric(result, errors=errors)
    return converted.tolist()


def validate_columns(
    df: pd.DataFrame,
    required_columns: List[str],
) -> Dict[str, bool]:
    """
    Validate that a DataFrame contains all required columns.

    Args:
        df: Input DataFrame.
        required_columns: List of column names that must be present.

    Returns:
        Dict mapping column name → whether it exists.
    """
    return {col: col in df.columns for col in required_columns}


def handle_empty_dataframe(
    df: pd.DataFrame,
    fallback_value: Any = None,
) -> Union[pd.DataFrame, Any]:
    """
    Handle empty DataFrame gracefully.

    Args:
        df: Input DataFrame to check.
        fallback_value: Value to return if DataFrame is empty.

    Returns:
        Original DataFrame or fallback value.
    """
    if df.empty:
        warnings.warn("Empty DataFrame encountered. Returning fallback value.", UserWarning)
        return fallback_value
    if len(df) > 0 and df.isna().all().all():
        warnings.warn("DataFrame contains only NaN values. Results may be unreliable.", UserWarning)
    return df
