"""Preview tables and render charts only when a user asks for them."""

from __future__ import annotations

import json
import math
import warnings
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd

from tableflow.core.data_loader import is_tabular, load_table
from tableflow.core.dataframe_profiler import profile_dataframe
from tableflow.core.naming import new_artifact_name


SUPPORTED_CHART_TYPES = ("bar", "line", "scatter", "histogram")


class VisualizationError(ValueError):
    """Raised when a file or chart request cannot be visualized."""


def build_preview(
    path: str | Path,
    workspace_root: str | Path | None = None,
    sample_rows: int = 12,
    sheet: str | None = None,
) -> dict[str, Any]:
    """Return a cheap table preview without generating any chart artifacts."""
    resolved = _resolve_tabular(path)
    df = load_table(resolved, workspace_root=workspace_root, sheet=sheet)
    if df is None:
        # Provide more detailed error message
        import logging
        logger = logging.getLogger(__name__)
        logger.warning(
            "build_preview: load_table returned None for %s (workspace_root=%s, resolved=%s)",
            path, workspace_root, resolved
        )
        raise VisualizationError(
            f"无法读取表格文件：{resolved.name}。请检查文件格式是否正确（支持CSV、Excel、JSON、Parquet），"
            f"或文件是否损坏。文件路径：{resolved}"
        )
    df = _normalize_columns(df)
    if df.empty:
        raise VisualizationError("表格为空，无法预览")

    # List available sheets for Excel files
    sheets: list[str] = []
    if resolved.suffix.lower() in {".xlsx", ".xls"}:
        try:
            import pandas as _pd
            xl = _pd.ExcelFile(resolved)
            sheets = xl.sheet_names
            xl.close()
        except Exception:
            pass

    profile = _jsonable(profile_dataframe(df, sample_rows=5, include_head=False))
    head = [_jsonable(row) for row in df.head(sample_rows).to_dict(orient="records")]
    return {
        "name": resolved.name,
        "rows": int(len(df)),
        "column_count": int(len(df.columns)),
        "columns": profile.get("columns", []),
        "head": head,
        "truncated": len(df) > sample_rows,
        "sheets": sheets,
    }


def recommend_charts(
    path: str | Path,
    workspace_root: str | Path | None = None,
    max_count: int = 6,
) -> list[dict[str, Any]]:
    """Recommend chart configurations without rendering charts.

    This is intentionally deterministic and fast. It can later be replaced by
    an LLM-backed recommender while preserving the same response shape.
    """
    resolved = _resolve_tabular(path)
    df = load_table(resolved, workspace_root=workspace_root)
    if df is None:
        raise VisualizationError(f"无法读取表格文件：{resolved.name}")
    df = _normalize_columns(df)
    if df.empty:
        return []  # Return empty list for empty DataFrame

    numeric = _numeric_columns(df)
    categorical = _categorical_columns(df)
    temporal = _temporal_columns(df)
    recs: list[dict[str, Any]] = []

    if temporal and numeric:
        x, y = temporal[0], numeric[0]
        recs.append(_rec("line", x, y, f"{y} 随 {x} 的变化", "适合查看时间趋势"))

    for cat in categorical[:2]:
        if numeric:
            y = numeric[0]
            recs.append(_rec("bar", cat, y, f"按 {cat} 汇总 {y}", "适合比较不同类别的数值"))
        else:
            recs.append(_rec("bar", cat, None, f"{cat} 的记录数分布", "适合查看类别分布"))

    if len(numeric) >= 2:
        recs.append(
            _rec(
                "scatter",
                numeric[0],
                numeric[1],
                f"{numeric[0]} 与 {numeric[1]} 的关系",
                "适合查看两个数值字段的相关关系",
            )
        )

    if numeric:
        recs.append(_rec("histogram", numeric[0], None, f"{numeric[0]} 的分布", "适合查看数值分布"))

    seen: set[tuple[str, str | None, str | None]] = set()
    unique: list[dict[str, Any]] = []
    for rec in recs:
        key = (rec["chart_type"], rec.get("x"), rec.get("y"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(rec)
        if len(unique) >= max_count:
            break
    return unique


def render_chart(
    path: str | Path,
    output_dir: str | Path,
    workspace_root: str | Path | None = None,
    chart_type: str = "bar",
    x: str | None = None,
    y: str | None = None,
    title: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Render a user-selected chart and return artifact metadata."""
    resolved = _resolve_tabular(path)
    df = load_table(resolved, workspace_root=workspace_root)
    if df is None:
        raise VisualizationError(f"无法读取表格文件：{resolved.name}")
    df = _normalize_columns(df)
    if df.empty:
        raise VisualizationError("表格为空，无法生成图表")

    chart_type = chart_type.lower().strip()
    if chart_type not in SUPPORTED_CHART_TYPES:
        raise VisualizationError(f"暂不支持图表类型：{chart_type}")

    limit = max(1, min(int(limit or 20), 100))
    _setup_matplotlib()
    fig, ax = plt.subplots(figsize=(8.4, 4.8))
    _style_axes(ax)

    payload: dict[str, Any]
    if chart_type == "bar":
        payload = _draw_bar(ax, df, x=x, y=y, limit=limit)
    elif chart_type == "line":
        payload = _draw_line(ax, df, x=x, y=y, limit=limit)
    elif chart_type == "scatter":
        payload = _draw_scatter(ax, df, x=x, y=y, limit=limit)
    else:
        payload = _draw_histogram(ax, df, column=y or x, limit=limit)

    final_title = title.strip() if title and title.strip() else payload["title"]
    ax.set_title(final_title, pad=16, fontsize=14, weight="semibold", color="#0f172a", loc="left")
    fig.tight_layout()

    chart_id = new_artifact_name(chart_type)
    chart_dir = Path(output_dir) / "charts"
    chart_dir.mkdir(parents=True, exist_ok=True)
    image_path = chart_dir / f"{chart_id}.png"
    spec_path = chart_dir / f"{chart_id}.json"
    fig.savefig(image_path, dpi=160, bbox_inches="tight", facecolor="white")
    plt.close(fig)

    spec = {
        "chart_id": chart_id,
        "chart_type": chart_type,
        "title": final_title,
        "source": str(resolved),
        "x": payload.get("x"),
        "y": payload.get("y"),
        "data": payload.get("data", []),
        "image_path": str(image_path),
    }
    with spec_path.open("w", encoding="utf-8") as fh:
        json.dump(_jsonable(spec), fh, ensure_ascii=False, indent=2)

    return {
        "chart_id": chart_id,
        "chart_type": chart_type,
        "title": final_title,
        "image_path": str(image_path),
        "spec_path": str(spec_path),
        "spec": _jsonable(spec),
    }


def _resolve_tabular(path: str | Path) -> Path:
    resolved = Path(path)
    if not resolved.is_file():
        raise VisualizationError(f"文件不存在：{resolved}")
    if not is_tabular(resolved):
        raise VisualizationError(f"暂不支持预览该文件类型：{resolved.suffix or resolved.name}")
    return resolved


def _normalize_columns(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    # Pandas permits duplicate column labels, but selecting one of those labels
    # returns a DataFrame instead of a Series.  Downstream profiling/grouping
    # then fails with errors such as "Grouper ... not 1-dimensional".  Give
    # every column a stable, user-visible name at the visualization boundary.
    raw_names = [str(c) for c in df.columns]
    reserved = set(raw_names)
    used: set[str] = set()
    normalized: list[str] = []
    for base in raw_names:
        candidate = base
        if candidate in used:
            suffix = 2
            candidate = f"{base} ({suffix})"
            while candidate in used or candidate in reserved:
                suffix += 1
                candidate = f"{base} ({suffix})"
        used.add(candidate)
        normalized.append(candidate)
    df.columns = normalized
    # Filter out special columns that are not suitable for visualization
    # (rownames is often added from R data formats or database queries)
    special_cols = {"rownames", "index", "_index", "level_0"}
    drop_cols = [c for c in df.columns if c.lower() in special_cols]
    if drop_cols:
        df = df.drop(columns=drop_cols)
    return df


def _rec(
    chart_type: str,
    x: str | None,
    y: str | None,
    title: str,
    reason: str,
) -> dict[str, Any]:
    return {
        "chart_type": chart_type,
        "x": x,
        "y": y,
        "title": title,
        "reason": reason,
    }


def _numeric_columns(df: pd.DataFrame) -> list[str]:
    return [str(c) for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]


def _categorical_columns(df: pd.DataFrame) -> list[str]:
    out: list[str] = []
    row_count = max(len(df), 1)
    for col in df.columns:
        if pd.api.types.is_numeric_dtype(df[col]):
            continue
        unique = int(df[col].nunique(dropna=True))
        if 1 < unique <= min(50, max(10, row_count // 2)):
            out.append(str(col))
    return out


def _temporal_columns(df: pd.DataFrame) -> list[str]:
    out: list[str] = []
    for col in df.columns:
        series = df[col]
        if pd.api.types.is_datetime64_any_dtype(series):
            out.append(str(col))
            continue
        if pd.api.types.is_object_dtype(series):
            sample = series.dropna().astype(str).head(100)
            if len(sample) < 3:
                continue
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", UserWarning)
                parsed = pd.to_datetime(sample, errors="coerce")
            if float(parsed.notna().mean()) >= 0.75:
                out.append(str(col))
    return out


def _column(df: pd.DataFrame, name: str | None, fallback: list[str]) -> str:
    if name and name in df.columns:
        return name
    if fallback:
        return fallback[0]
    raise VisualizationError("没有找到适合的列")


def _draw_bar(
    ax: Any,
    df: pd.DataFrame,
    x: str | None,
    y: str | None,
    limit: int,
) -> dict[str, Any]:
    x_col = _column(df, x, _categorical_columns(df) or [str(df.columns[0])])
    actual_y: str | None = None
    if (
        y
        and y != x_col
        and y in df.columns
        and pd.api.types.is_numeric_dtype(df[y])
    ):
        actual_y = y
        sub = df[[x_col, actual_y]].dropna()
        grouped = (
            sub.groupby(x_col, dropna=True)[actual_y]
            .sum()
            .sort_values(ascending=False)
            .head(limit)
        )
        ylabel = actual_y
        title = f"按 {x_col} 汇总 {actual_y}"
    else:
        grouped = df[x_col].dropna().astype(str).value_counts().head(limit)
        ylabel = "记录数"
        title = f"{x_col} 的记录数分布"
    cats = [str(v) for v in grouped.index.tolist()]
    vals = [float(v) for v in grouped.tolist()]
    ax.bar(cats, vals, color="#475569", edgecolor="white", linewidth=0.6, zorder=3)
    ax.set_xlabel(x_col)
    ax.set_ylabel(ylabel)
    ax.tick_params(axis="x", rotation=25)
    if len(cats) <= 15:
        ymax = max(vals) if vals else 0
        for i, v in enumerate(vals):
            ax.text(
                i,
                v + ymax * 0.015,
                _fmt_value(v),
                ha="center",
                va="bottom",
                fontsize=9,
                color="#64748b",
                zorder=4,
            )
    return {
        "title": title,
        "x": x_col,
        "y": actual_y,
        "data": [{"category": c, "value": v} for c, v in zip(cats, vals)],
    }


def _draw_line(
    ax: Any,
    df: pd.DataFrame,
    x: str | None,
    y: str | None,
    limit: int,
) -> dict[str, Any]:
    x_col = _column(df, x, _temporal_columns(df) or [str(df.columns[0])])
    if y and y == x_col:
        raise VisualizationError("X 轴和 Y 轴不能使用同一列")
    numeric = [col for col in _numeric_columns(df) if col != x_col]
    y_col = _column(df, y, numeric)
    if not pd.api.types.is_numeric_dtype(df[y_col]):
        raise VisualizationError(f"Y 轴必须选择数值列：{y_col}")
    data = df[[x_col, y_col]].dropna().copy()
    if data.empty:
        raise VisualizationError("所选列没有可绘制的数据")
    parsed = pd.to_datetime(data[x_col], errors="coerce")
    if parsed.notna().mean() >= 0.75:
        data[x_col] = parsed
    data = data.sort_values(x_col).head(limit)
    ax.plot(
        data[x_col].astype(str),
        pd.to_numeric(data[y_col], errors="coerce"),
        marker="o",
        markersize=5,
        markerfacecolor="#475569",
        markeredgecolor="white",
        markeredgewidth=1,
        linewidth=2.2,
        color="#475569",
        zorder=3,
    )
    ax.set_xlabel(x_col)
    ax.set_ylabel(y_col)
    ax.tick_params(axis="x", rotation=25)
    return {
        "title": f"{y_col} 随 {x_col} 的变化",
        "x": x_col,
        "y": y_col,
        "data": _records(data[[x_col, y_col]]),
    }


def _draw_scatter(
    ax: Any,
    df: pd.DataFrame,
    x: str | None,
    y: str | None,
    limit: int,
) -> dict[str, Any]:
    numeric = _numeric_columns(df)
    x_col = _column(df, x, numeric)
    if not pd.api.types.is_numeric_dtype(df[x_col]):
        raise VisualizationError(f"X 轴必须选择数值列：{x_col}")
    if y and y == x_col:
        raise VisualizationError("散点图的 X 轴和 Y 轴不能使用同一列")
    remaining = [c for c in numeric if c != x_col]
    y_col = _column(df, y, remaining)
    if not pd.api.types.is_numeric_dtype(df[y_col]):
        raise VisualizationError(f"Y 轴必须选择数值列：{y_col}")
    data = df[[x_col, y_col]].dropna().head(max(limit, 100))
    if data.empty:
        raise VisualizationError("所选列没有可绘制的数据")
    ax.scatter(
        pd.to_numeric(data[x_col], errors="coerce"),
        pd.to_numeric(data[y_col], errors="coerce"),
        s=42,
        color="#475569",
        alpha=0.68,
        edgecolors="white",
        linewidths=0.6,
        zorder=3,
    )
    ax.set_xlabel(x_col)
    ax.set_ylabel(y_col)
    return {
        "title": f"{x_col} 与 {y_col} 的关系",
        "x": x_col,
        "y": y_col,
        "data": _records(data[[x_col, y_col]]),
    }


def _draw_histogram(
    ax: Any,
    df: pd.DataFrame,
    column: str | None,
    limit: int,
) -> dict[str, Any]:
    col = _column(df, column, _numeric_columns(df))
    values = pd.to_numeric(df[col], errors="coerce").dropna()
    if values.empty:
        raise VisualizationError("所选列没有可绘制的数值")
    bins = min(30, max(8, int(math.sqrt(min(len(values), max(limit, 100))))))
    ax.hist(values, bins=bins, color="#475569", edgecolor="white", linewidth=0.6, alpha=0.92, zorder=3)
    ax.set_xlabel(col)
    ax.set_ylabel("频数")
    return {
        "title": f"{col} 的分布",
        "x": col,
        "y": None,
        "data": [{"value": float(v)} for v in values.head(200).tolist()],
    }


def _style_axes(ax: Any) -> None:
    ax.grid(True, axis="y", color="#eef2f6", linewidth=0.8, zorder=0)
    ax.grid(False, axis="x")
    ax.set_axisbelow(True)
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#e2e8f0")
    ax.spines["bottom"].set_color("#e2e8f0")
    ax.spines["left"].set_linewidth(0.8)
    ax.spines["bottom"].set_linewidth(0.8)


def _setup_matplotlib() -> None:
    # NOTE: matplotlib does NOT do per-character font fallback like browsers.
    # Chart text is mostly Chinese (column names, titles), so a CJK-capable
    # font MUST come first — otherwise Latin-only fonts (Arial) get picked and
    # Chinese glyphs render as tofu boxes. PingFang SC / Microsoft YaHei also
    # cover Latin acceptably.
    candidates = [
        "PingFang SC",
        "Hiragino Sans GB",
        "Heiti SC",
        "STHeiti",
        "Microsoft YaHei",
        "SimHei",
        "Noto Sans CJK SC",
        # matplotlib reads only the FIRST face of a .ttc, which on Ubuntu
        # registers as "Noto Sans CJK JP"; it still has all SC glyphs.
        "Noto Sans CJK JP",
        # Ubuntu/Debian servers: fonts-wqy-zenhei registers under this name.
        "WenQuanYi Zen Hei",
        "Arial Unicode MS",
        "Inter",
        "Helvetica Neue",
        "Arial",
    ]
    plt.rcParams.update(
        {
            "font.family": "sans-serif",
            "font.sans-serif": candidates + plt.rcParams.get("font.sans-serif", []),
            "axes.unicode_minus": False,
            "figure.facecolor": "white",
            "axes.facecolor": "white",
            "axes.edgecolor": "#e2e8f0",
            "axes.labelcolor": "#475569",
            "axes.labelsize": 11,
            "axes.titlesize": 14,
            "axes.titleweight": "semibold",
            "axes.titlecolor": "#0f172a",
            "xtick.color": "#64748b",
            "ytick.color": "#64748b",
            "xtick.labelsize": 10,
            "ytick.labelsize": 10,
            "grid.color": "#eef2f6",
            "grid.linewidth": 0.8,
            "axes.linewidth": 0.8,
        }
    )


def _records(df: pd.DataFrame) -> list[dict[str, Any]]:
    return [_jsonable(row) for row in df.to_dict(orient="records")]


def _fmt_value(value: float) -> str:
    """Compact label for bar value annotations (e.g. 1.2k, 3.4M)."""
    av = abs(value)
    if av >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if av >= 1_000:
        return f"{value / 1_000:.1f}k"
    if av > 0 and av < 1:
        return f"{value:.2f}"
    return f"{value:g}"


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, tuple):
        return [_jsonable(v) for v in value]
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        try:
            return _jsonable(value.item())
        except Exception:
            pass
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    return value
