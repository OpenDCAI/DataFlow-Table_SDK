"""Advanced conversation visualization specs and ECharts rendering.

This module is intentionally still deterministic: the LLM may propose a rich
plan, but all data transforms, field validation, and renderer output are
controlled here. The result is an ECharts option JSON artifact that the web UI
can render interactively.
"""

from __future__ import annotations

import json
import math
import warnings
from pathlib import Path
from typing import Any

import pandas as pd

from tableflow.core.data_loader import load_table
from tableflow.core.naming import new_artifact_name

from .service import VisualizationError, _jsonable, _normalize_columns, _resolve_tabular


SUPPORTED_ADVANCED_CHART_TYPES = (
    "bar",
    "horizontal_bar",
    "line",
    "area",
    "scatter",
    "bubble",
    "histogram",
    "box",
    "pie",
    "donut",
    "heatmap",
    "dashboard",
)


def render_echarts_visualization(
    path: str | Path,
    output_dir: str | Path,
    *,
    task: str = "",
    plan: dict[str, Any] | None = None,
    chart_type: str | None = None,
    x: str | None = None,
    y: str | None = None,
    title: str | None = None,
    limit: int = 20,
    workspace_root: str | Path | None = None,
) -> dict[str, Any]:
    """Render one advanced ECharts spec artifact for conversation visualization."""
    resolved = _resolve_tabular(path)
    df = load_table(resolved, workspace_root=workspace_root)
    if df is None:
        raise VisualizationError(f"无法读取表格文件：{resolved.name}")
    df = _normalize_columns(df)
    if df.empty:
        raise VisualizationError("表格为空，无法生成图表")

    plan = dict(plan or {})
    chosen_type = _safe_chart_type(chart_type or plan.get("chart_type"))
    chosen_x = _safe_col(df, x or plan.get("x"))
    chosen_y = _safe_col(df, y or plan.get("y"))
    chosen_title = str(title or plan.get("title") or "").strip()
    chosen_limit = _safe_limit(limit or plan.get("limit") or 20)

    spec = _build_spec(
        df,
        task=task,
        plan=plan,
        chart_type=chosen_type,
        x=chosen_x,
        y=chosen_y,
        title=chosen_title,
        limit=chosen_limit,
        source_name=resolved.name,
    )

    chart_id = new_artifact_name(spec["chart_type"])
    chart_dir = Path(output_dir) / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    spec_path = chart_dir / f"{chart_id}.echarts.json"

    spec.update(
        {
            "chart_id": chart_id,
            "source": str(resolved),
            "spec_path": str(spec_path),
        }
    )
    with spec_path.open("w", encoding="utf-8") as fh:
        json.dump(_jsonable(spec), fh, ensure_ascii=False, indent=2)

    return {
        "chart_id": chart_id,
        "chart_type": spec["chart_type"],
        "title": spec["title"],
        "spec_path": str(spec_path),
        "spec": _jsonable(spec),
        "echarts_option": spec["echarts_option"],
    }


def _build_spec(
    df: pd.DataFrame,
    *,
    task: str,
    plan: dict[str, Any],
    chart_type: str | None,
    x: str | None,
    y: str | None,
    title: str,
    limit: int,
    source_name: str,
) -> dict[str, Any]:
    numeric = _numeric_columns(df)
    categorical = _categorical_columns(df)
    temporal = _temporal_columns(df)
    lowered = (task or "").lower()
    output_mode = str(plan.get("output_mode") or "").lower()

    if chart_type == "dashboard" or output_mode == "dashboard" or _looks_like_dashboard(lowered):
        return _dashboard_spec(df, numeric, categorical, temporal, title, limit, source_name)
    if chart_type in {"heatmap"} or ("热力" in task or "相关" in task or "correlation" in lowered):
        if len(numeric) >= 2:
            return _correlation_heatmap_spec(df, numeric, title or "数值字段相关性热力图")
    if chart_type in {"line", "area"} or (not chart_type and temporal):
        trend_x = _temporal_choice([x, y], temporal)
        trend_y = _numeric_choice([y, x], numeric)
        if trend_x and trend_y:
            return _trend_spec(df, trend_x, trend_y, title, limit, area=chart_type == "area")
    if chart_type in {"scatter", "bubble"} and len(numeric) >= 2:
        scatter_x, scatter_y = _two_numeric_choices(x, y, numeric)
        return _scatter_spec(df, scatter_x, scatter_y, title, limit, bubble=chart_type == "bubble")
    if chart_type in {"histogram"} and numeric:
        return _histogram_spec(df, _numeric_choice([y, x], numeric) or numeric[0], title, limit)
    if chart_type in {"box"} and numeric:
        return _box_spec(df, _numeric_choice([y, x], numeric) or numeric[0], title)
    if chart_type in {"pie", "donut"} and categorical and numeric:
        cat_x = _categorical_choice(df, [x, y], categorical)
        num_y = _numeric_choice([y, x], numeric)
        if cat_x and num_y:
            return _pie_spec(df, cat_x, num_y, title, limit, donut=chart_type == "donut")
    if categorical and numeric:
        cat_x = _categorical_choice(df, [x, y], categorical)
        num_y = _numeric_choice([y, x], numeric)
        if cat_x and num_y:
            horizontal = chart_type == "horizontal_bar" or _needs_horizontal(df, cat_x)
            return _bar_spec(df, cat_x, num_y, title, limit, horizontal=horizontal)
    if len(numeric) >= 2:
        scatter_x, scatter_y = _two_numeric_choices(x, y, numeric)
        return _scatter_spec(df, scatter_x, scatter_y, title, limit, bubble=False)
    if numeric:
        return _histogram_spec(df, numeric[0], title, limit)
    if categorical:
        return _count_bar_spec(df, x or categorical[0], title, limit)
    raise VisualizationError("没有找到适合生成高级图表的字段")


def _bar_spec(
    df: pd.DataFrame,
    x: str,
    y: str,
    title: str,
    limit: int,
    *,
    horizontal: bool,
) -> dict[str, Any]:
    work = df[[x, y]].copy()
    work[y] = pd.to_numeric(work[y], errors="coerce")
    data = (
        work.dropna(subset=[x, y])
        .groupby(x, dropna=False)[y]
        .sum()
        .sort_values(ascending=False)
        .head(limit)
    )
    if data.empty:
        raise VisualizationError(f"字段 {x} 和 {y} 没有可绘制的数据")
    labels = [str(v) for v in data.index.tolist()]
    values = [_num(v) for v in data.tolist()]
    final_title = title or f"按 {x} 汇总 {y} Top {len(labels)}"
    if horizontal:
        labels = list(reversed(labels))
        values = list(reversed(values))
    option = _base_option(final_title)
    option.update(
        {
            "grid": {"left": "18%" if horizontal else "8%", "right": "6%", "top": 72, "bottom": "12%"},
            "xAxis": {"type": "value" if horizontal else "category", "data": None if horizontal else labels},
            "yAxis": {"type": "category" if horizontal else "value", "data": labels if horizontal else None},
            "series": [
                {
                    "type": "bar",
                    "data": values,
                    "barMaxWidth": 32,
                    "label": {"show": True, "position": "right" if horizontal else "top"},
                    "itemStyle": {
                        "borderRadius": [0, 6, 6, 0] if horizontal else [6, 6, 0, 0],
                        "color": _bar_gradient(horizontal),
                    },
                }
            ],
        }
    )
    return _spec("horizontal_bar" if horizontal else "bar", final_title, option, x=x, y=y, rows=len(data))


def _count_bar_spec(df: pd.DataFrame, x: str, title: str, limit: int) -> dict[str, Any]:
    counts = df[x].dropna().astype(str).value_counts().head(limit)
    labels = list(reversed(counts.index.tolist()))
    values = list(reversed([int(v) for v in counts.tolist()]))
    final_title = title or f"{x} 记录数 Top {len(labels)}"
    option = _base_option(final_title)
    option.update(
        {
            "grid": {"left": "18%", "right": "6%", "top": 72, "bottom": "12%"},
            "xAxis": {"type": "value"},
            "yAxis": {"type": "category", "data": labels},
            "series": [
                {
                    "type": "bar",
                    "data": values,
                    "barMaxWidth": 30,
                    "label": {"show": True, "position": "right"},
                    "itemStyle": {"borderRadius": [0, 6, 6, 0], "color": _bar_gradient(True)},
                }
            ],
        }
    )
    return _spec("horizontal_bar", final_title, option, x=x, y="count", rows=len(counts))


def _trend_spec(
    df: pd.DataFrame,
    x: str,
    y: str,
    title: str,
    limit: int,
    *,
    area: bool,
) -> dict[str, Any]:
    work = df[[x, y]].dropna(subset=[x, y]).copy()
    work[x] = pd.to_datetime(work[x], errors="coerce")
    work[y] = pd.to_numeric(work[y], errors="coerce")
    work = work.dropna(subset=[x, y]).sort_values(x)
    if work.empty:
        raise VisualizationError(f"字段 {x} 和 {y} 没有可绘制的时间趋势数据")
    if len(work) > max(limit, 30):
        grouped = work.set_index(x)[y].resample(_time_rule(work[x])).sum().dropna()
        labels = [idx.strftime("%Y-%m-%d") for idx in grouped.index]
        values = [_num(v) for v in grouped.tolist()]
    else:
        labels = [v.strftime("%Y-%m-%d") for v in work[x].tolist()]
        values = [_num(v) for v in work[y].tolist()]
    final_title = title or f"{y} 随 {x} 的变化"
    option = _base_option(final_title)
    option.update(
        {
            "grid": {"left": "8%", "right": "5%", "top": 72, "bottom": "14%"},
            "xAxis": {"type": "category", "data": labels, "boundaryGap": False},
            "yAxis": {"type": "value"},
            "dataZoom": [{"type": "inside"}, {"type": "slider", "height": 18, "bottom": 8}],
            "series": [
                {
                    "type": "line",
                    "data": values,
                    "smooth": True,
                    "symbolSize": 6,
                    "lineStyle": {"width": 3, "color": "#475569"},
                    "itemStyle": {"color": "#475569"},
                    "areaStyle": {"color": _area_gradient()} if area else None,
                }
            ],
        }
    )
    return _spec("area" if area else "line", final_title, option, x=x, y=y, rows=len(values))


def _scatter_spec(df: pd.DataFrame, x: str, y: str, title: str, limit: int, *, bubble: bool) -> dict[str, Any]:
    work = df[[x, y]].copy()
    work[x] = pd.to_numeric(work[x], errors="coerce")
    work[y] = pd.to_numeric(work[y], errors="coerce")
    work = work.dropna().head(max(limit, 80))
    points = [[_num(a), _num(b)] for a, b in zip(work[x], work[y])]
    if not points:
        raise VisualizationError(f"字段 {x} 和 {y} 没有可绘制的散点数据")
    final_title = title or f"{x} 与 {y} 的关系"
    option = _base_option(final_title)
    option.update(
        {
            "grid": {"left": "8%", "right": "6%", "top": 72, "bottom": "12%"},
            "xAxis": {"type": "value", "name": x},
            "yAxis": {"type": "value", "name": y},
            "series": [
                {
                    "type": "scatter",
                    "data": points,
                    "symbolSize": 12 if bubble else 8,
                    "itemStyle": {"color": "#7c3aed", "opacity": 0.72},
                }
            ],
        }
    )
    return _spec("bubble" if bubble else "scatter", final_title, option, x=x, y=y, rows=len(points))


def _histogram_spec(df: pd.DataFrame, col: str, title: str, limit: int) -> dict[str, Any]:
    values = pd.to_numeric(df[col], errors="coerce").dropna()
    if values.empty:
        raise VisualizationError(f"{col} 不是可绘制分布的数值字段")
    bins = min(max(8, limit), 30)
    counts, edges = pd.cut(values, bins=bins, retbins=True, duplicates="drop")
    grouped = counts.value_counts().sort_index()
    labels = [f"{interval.left:.2g}-{interval.right:.2g}" for interval in grouped.index]
    final_title = title or f"{col} 分布"
    option = _base_option(final_title)
    option.update(
        {
            "grid": {"left": "8%", "right": "5%", "top": 72, "bottom": "18%"},
            "xAxis": {"type": "category", "data": labels, "axisLabel": {"rotate": 30}},
            "yAxis": {"type": "value"},
            "series": [
                {
                    "type": "bar",
                    "data": [int(v) for v in grouped.tolist()],
                    "barGap": 0,
                    "itemStyle": {"color": "#0f766e", "borderRadius": [4, 4, 0, 0]},
                }
            ],
        }
    )
    return _spec("histogram", final_title, option, x=col, y="count", rows=len(values))


def _box_spec(df: pd.DataFrame, col: str, title: str) -> dict[str, Any]:
    values = pd.to_numeric(df[col], errors="coerce").dropna()
    if values.empty:
        raise VisualizationError(f"{col} 不是可绘制箱线图的数值字段")
    stats = [
        _num(values.min()),
        _num(values.quantile(0.25)),
        _num(values.median()),
        _num(values.quantile(0.75)),
        _num(values.max()),
    ]
    final_title = title or f"{col} 箱线图"
    option = _base_option(final_title)
    option.update(
        {
            "grid": {"left": "8%", "right": "5%", "top": 72, "bottom": "12%"},
            "xAxis": {"type": "category", "data": [col]},
            "yAxis": {"type": "value"},
            "series": [{"type": "boxplot", "data": [stats], "itemStyle": {"color": "#f8fafc", "borderColor": "#475569"}}],
        }
    )
    return _spec("box", final_title, option, x=col, y=col, rows=len(values))


def _pie_spec(df: pd.DataFrame, x: str, y: str, title: str, limit: int, *, donut: bool) -> dict[str, Any]:
    work = df[[x, y]].copy()
    work[y] = pd.to_numeric(work[y], errors="coerce")
    data = (
        work.dropna(subset=[x, y])
        .groupby(x, dropna=False)[y]
        .sum()
        .sort_values(ascending=False)
        .head(limit)
    )
    if data.empty:
        raise VisualizationError(f"字段 {x} 和 {y} 没有可绘制的数据")
    items = [{"name": str(k), "value": _num(v)} for k, v in data.items()]
    final_title = title or f"{x} 构成占比"
    option = _base_option(final_title)
    option.update(
        {
            "legend": {"orient": "vertical", "right": 8, "top": 72},
            "series": [
                {
                    "type": "pie",
                    "radius": ["42%", "68%"] if donut else "68%",
                    "center": ["42%", "55%"],
                    "data": items,
                    "label": {"formatter": "{b}: {d}%"},
                    "itemStyle": {"borderColor": "#fff", "borderWidth": 2},
                }
            ],
        }
    )
    return _spec("donut" if donut else "pie", final_title, option, x=x, y=y, rows=len(data))


def _correlation_heatmap_spec(df: pd.DataFrame, numeric: list[str], title: str) -> dict[str, Any]:
    cols = numeric[:8]
    corr = df[cols].corr(numeric_only=True).fillna(0)
    values = []
    for i, row_name in enumerate(cols):
        for j, col_name in enumerate(cols):
            values.append([j, i, round(float(corr.loc[row_name, col_name]), 3)])
    option = _base_option(title)
    option.update(
        {
            "grid": {"left": "12%", "right": "12%", "top": 86, "bottom": "12%"},
            "xAxis": {"type": "category", "data": cols, "axisLabel": {"rotate": 30}},
            "yAxis": {"type": "category", "data": cols},
            "visualMap": {
                "min": -1,
                "max": 1,
                "calculable": True,
                "orient": "horizontal",
                "left": "center",
                "bottom": 2,
                "inRange": {"color": ["#1d4ed8", "#f8fafc", "#b91c1c"]},
            },
            "series": [{"type": "heatmap", "data": values, "label": {"show": True}}],
        }
    )
    return _spec("heatmap", title, option, rows=len(df))


def _dashboard_spec(
    df: pd.DataFrame,
    numeric: list[str],
    categorical: list[str],
    temporal: list[str],
    title: str,
    limit: int,
    source_name: str,
) -> dict[str, Any]:
    final_title = title or f"{source_name} 数据概览"
    if categorical and numeric:
        base = _bar_spec(df, categorical[0], numeric[0], final_title, limit, horizontal=True)
        option = base["echarts_option"]
        option["title"]["subtext"] = f"rows={len(df):,} · cols={len(df.columns):,} · Top {min(limit, len(df))} 自动汇总"
        base["chart_type"] = "dashboard"
        base["narrative"] = f"自动选择 {categorical[0]} 作为维度，{numeric[0]} 作为指标，并按指标降序展示 Top {limit}。"
        return base
    if temporal and numeric:
        base = _trend_spec(df, temporal[0], numeric[0], final_title, limit, area=True)
        base["chart_type"] = "dashboard"
        base["narrative"] = f"自动选择 {temporal[0]} 作为时间轴，{numeric[0]} 作为指标展示趋势。"
        return base
    if len(numeric) >= 2:
        base = _correlation_heatmap_spec(df, numeric, final_title)
        base["chart_type"] = "dashboard"
        base["narrative"] = "自动选择多个数值字段，展示相关性热力图。"
        return base
    if numeric:
        base = _histogram_spec(df, numeric[0], final_title, limit)
        base["chart_type"] = "dashboard"
        base["narrative"] = f"自动选择 {numeric[0]} 展示数值分布。"
        return base
    text_columns = [str(c) for c in df.columns if not pd.api.types.is_numeric_dtype(df[c])]
    if text_columns:
        base = _count_bar_spec(df, text_columns[0], final_title, limit)
        base["chart_type"] = "dashboard"
        base["narrative"] = f"自动选择 {text_columns[0]} 展示记录数分布。"
        return base
    raise VisualizationError("没有找到适合生成高级图表的字段")


def _spec(
    chart_type: str,
    title: str,
    option: dict[str, Any],
    *,
    x: str | None = None,
    y: str | None = None,
    rows: int = 0,
) -> dict[str, Any]:
    return {
        "kind": "echarts",
        "version": "2.0",
        "chart_type": chart_type,
        "title": title,
        "x": x,
        "y": y,
        "rows": rows,
        "echarts_option": _clean_option(option),
        "narrative": "",
    }


def _base_option(title: str) -> dict[str, Any]:
    return {
        "backgroundColor": "#ffffff",
        "title": {
            "text": title,
            "left": 12,
            "top": 10,
            "textStyle": {
                "fontSize": 16,
                "fontWeight": 600,
                "color": "#0f172a",
                "fontFamily": "Inter, -apple-system, 'Segoe UI', 'PingFang SC', 'Microsoft YaHei', sans-serif",
            },
            "subtextStyle": {"fontSize": 12, "color": "#64748b"},
        },
        "tooltip": {
            "trigger": "axis",
            "backgroundColor": "rgba(255,255,255,0.96)",
            "borderColor": "#e2e8f0",
            "borderWidth": 1,
            "textStyle": {"color": "#0f172a"},
        },
        "color": ["#475569", "#64748b", "#94a3b8", "#0f766e", "#7c3aed", "#0891b2"],
    }


def _clean_option(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clean_option(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_clean_option(v) for v in value]
    return _jsonable(value)


def _safe_chart_type(chart_type: Any) -> str | None:
    if chart_type is None:
        return None
    text = str(chart_type).strip().lower()
    aliases = {
        "column": "bar",
        "column_chart": "bar",
        "ranked_bar": "horizontal_bar",
        "hbar": "horizontal_bar",
        "density": "histogram",
        "violin": "box",
        "corr": "heatmap",
        "correlation": "heatmap",
    }
    text = aliases.get(text, text)
    return text if text in SUPPORTED_ADVANCED_CHART_TYPES else None


def _safe_col(df: pd.DataFrame, col: Any) -> str | None:
    if col is None:
        return None
    text = str(col)
    return text if text in df.columns else None


def _numeric_choice(candidates: list[str | None], numeric: list[str]) -> str | None:
    for col in candidates:
        if col in numeric:
            return col
    return numeric[0] if numeric else None


def _temporal_choice(candidates: list[str | None], temporal: list[str]) -> str | None:
    for col in candidates:
        if col in temporal:
            return col
    return temporal[0] if temporal else None


def _two_numeric_choices(x: str | None, y: str | None, numeric: list[str]) -> tuple[str, str]:
    first = x if x in numeric else numeric[0]
    if y in numeric and y != first:
        second = y
    else:
        second = next((col for col in numeric if col != first), numeric[0])
    return first, second


def _categorical_choice(
    df: pd.DataFrame,
    candidates: list[str | None],
    categorical: list[str],
) -> str | None:
    non_numeric = [str(c) for c in df.columns if not pd.api.types.is_numeric_dtype(df[c])]
    for col in candidates:
        if col in categorical or col in non_numeric:
            return col
    if categorical:
        return categorical[0]
    return non_numeric[0] if non_numeric else None


def _safe_limit(value: Any) -> int:
    try:
        return max(3, min(int(value), 50))
    except (TypeError, ValueError):
        return 20


def _numeric_columns(df: pd.DataFrame) -> list[str]:
    return [str(c) for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]


def _categorical_columns(df: pd.DataFrame) -> list[str]:
    out: list[str] = []
    row_count = max(len(df), 1)
    for col in df.columns:
        if pd.api.types.is_numeric_dtype(df[col]):
            continue
        unique = int(df[col].nunique(dropna=True))
        if 1 < unique <= min(80, max(12, row_count // 2)):
            out.append(str(col))
    return out


def _temporal_columns(df: pd.DataFrame) -> list[str]:
    out: list[str] = []
    for col in df.columns:
        series = df[col]
        if pd.api.types.is_datetime64_any_dtype(series):
            out.append(str(col))
            continue
        sample = series.dropna().astype(str).head(100)
        if len(sample) < 3:
            continue
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            parsed = pd.to_datetime(sample, errors="coerce")
        if float(parsed.notna().mean()) >= 0.75:
            out.append(str(col))
    return out


def _needs_horizontal(df: pd.DataFrame, col: str) -> bool:
    sample = df[col].dropna().astype(str).head(50)
    return bool(len(sample) and max(len(v) for v in sample) > 8)


def _time_rule(values: pd.Series) -> str:
    span = values.max() - values.min()
    if span.days > 365 * 2:
        return "QS"
    if span.days > 120:
        return "MS"
    if span.days > 30:
        return "W"
    return "D"


def _looks_like_dashboard(text: str) -> bool:
    keywords = ("复杂", "好看", "展示", "dashboard", "看板", "概览", "overview", "高级")
    return any(k in text for k in keywords)


def _num(value: Any) -> float | int:
    if value is None:
        return 0
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0
    if math.isfinite(num) and num.is_integer():
        return int(num)
    return num if math.isfinite(num) else 0


def _bar_gradient(horizontal: bool) -> dict[str, Any]:
    return {
        "type": "linear",
        "x": 0,
        "y": 0,
        "x2": 1 if horizontal else 0,
        "y2": 0 if horizontal else 1,
        "colorStops": [
            {"offset": 0, "color": "#475569"},
            {"offset": 1, "color": "#7c3aed"},
        ],
    }


def _area_gradient() -> dict[str, Any]:
    return {
        "type": "linear",
        "x": 0,
        "y": 0,
        "x2": 0,
        "y2": 1,
        "colorStops": [
            {"offset": 0, "color": "rgba(37, 99, 235, 0.28)"},
            {"offset": 1, "color": "rgba(37, 99, 235, 0.02)"},
        ],
    }
