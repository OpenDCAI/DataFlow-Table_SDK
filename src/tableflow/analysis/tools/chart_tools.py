"""Chart-rendering tools (seaborn-themed, with on-figure value annotations).

Each public `render_*` function returns a `ChartRecord` describing the saved
PNG and the data behind it. The same primitives are wrapped as MCP `@tool`
functions so the orchestrator can call them, and they're exposed directly so
the offline `report_builder` can reuse them without a live SDK session.

Design choices for the visuals:
- seaborn `whitegrid` theme
- a curated palette + accent colors so all charts share a look
- explicit value labels on bars/pies for self-explaining figures
- larger title font, light grid lines, no chart border noise
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import matplotlib
matplotlib.use("Agg")  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import seaborn as sns  # noqa: E402

from claude_agent_sdk import tool

from tableflow.core.naming import new_artifact_name

logger = logging.getLogger(__name__)


CHART_DIR_ENV = "INSIGHT_SDK_CHART_DIR"
DEFAULT_CHART_DIR = "./_charts"

PALETTE_PRIMARY = "#2563eb"
PALETTE_ACCENT = "#10b981"
PALETTE_WARM = "#f59e0b"
PALETTE_DANGER = "#ef4444"
PALETTE_VIOLET = "#8b5cf6"
PALETTE_SEQUENCE = sns.color_palette("Set2", 10).as_hex()
PALETTE_DIVERGING = sns.color_palette("RdBu_r", 11).as_hex()


@dataclass
class ChartRecord:
    chart_id: str
    title: str
    chart_type: str
    image_path: str
    data_path: str
    sources: List[str] = field(default_factory=list)
    caption: str = ""
    notes: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _chart_dir() -> Path:
    base = Path(os.environ.get(CHART_DIR_ENV, DEFAULT_CHART_DIR))
    base.mkdir(parents=True, exist_ok=True)
    return base


def _new_chart_id(prefix: str) -> str:
    return new_artifact_name(prefix)


def _setup_theme() -> None:
    candidates = [
        "PingFang SC",
        "Hiragino Sans GB",
        "Heiti SC",
        "STHeiti",
        "Microsoft YaHei",
        "SimHei",
        "Noto Sans CJK SC",
        "Arial Unicode MS",
    ]
    sns.set_theme(style="whitegrid", context="talk", palette="Set2")
    plt.rcParams.update({
        "font.sans-serif": candidates + plt.rcParams.get("font.sans-serif", []),
        "axes.unicode_minus": False,
        "axes.titleweight": "semibold",
        "axes.titlesize": 15,
        "axes.labelsize": 11,
        "axes.labelcolor": "#374151",
        "axes.edgecolor": "#e5e7eb",
        "xtick.color": "#4b5563",
        "ytick.color": "#4b5563",
        "xtick.labelsize": 10,
        "ytick.labelsize": 10,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "grid.color": "#e5e7eb",
        "grid.linewidth": 0.6,
        "figure.facecolor": "white",
    })


def _save_chart(
    fig,
    chart_id: str,
    title: str,
    chart_type: str,
    data_payload: Dict[str, Any],
    sources: Sequence[str],
    caption: str,
) -> ChartRecord:
    base = _chart_dir()
    image_path = base / f"{chart_id}.png"
    data_path = base / f"{chart_id}.json"
    fig.tight_layout()
    fig.savefig(image_path, dpi=160, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    with open(data_path, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "chart_id": chart_id,
                "title": title,
                "chart_type": chart_type,
                "sources": list(sources),
                "caption": caption,
                "data": data_payload,
            },
            fh, ensure_ascii=False, indent=2, default=str,
        )
    return ChartRecord(
        chart_id=chart_id, title=title, chart_type=chart_type,
        image_path=str(image_path), data_path=str(data_path),
        sources=list(sources), caption=caption,
    )


def _format_value(v: float) -> str:
    av = abs(v)
    if av >= 10_000:
        return f"{v/1000:.1f}k"
    if av >= 100:
        return f"{v:.0f}"
    if av >= 1:
        return f"{v:.1f}"
    return f"{v:.2f}"


def render_line(
    x: Sequence[Any],
    y: Sequence[float],
    title: str,
    xlabel: str = "",
    ylabel: str = "",
    sources: Sequence[str] = (),
    caption: str = "",
    annotate_extrema: bool = True,
    second_y: Optional[Sequence[float]] = None,
    second_label: str = "",
) -> ChartRecord:
    _setup_theme()
    chart_id = _new_chart_id("line")
    fig, ax = plt.subplots(figsize=(8, 4.4))
    xs = list(x); ys = list(y)
    ax.plot(xs, ys, marker="o", linewidth=2.4, color=PALETTE_PRIMARY,
            markersize=6, markerfacecolor="white", markeredgewidth=1.6,
            markeredgecolor=PALETTE_PRIMARY, label=ylabel or "value")
    ax.fill_between(range(len(xs)), ys, alpha=0.08, color=PALETTE_PRIMARY)
    if annotate_extrema and ys:
        max_i = max(range(len(ys)), key=lambda i: ys[i])
        min_i = min(range(len(ys)), key=lambda i: ys[i])
        for i, color, tag in [(max_i, PALETTE_DANGER, "峰值"),
                              (min_i, PALETTE_ACCENT, "低点")]:
            ax.annotate(
                f"{tag} {_format_value(ys[i])}",
                xy=(xs[i], ys[i]),
                xytext=(0, 14 if i == max_i else -22),
                textcoords="offset points", ha="center",
                fontsize=10, color=color, weight="bold",
                arrowprops=dict(arrowstyle="-", color=color, lw=0.8),
            )
    if second_y is not None and len(second_y) == len(xs):
        ax2 = ax.twinx()
        ax2.plot(xs, list(second_y), color=PALETTE_WARM, linewidth=2,
                 linestyle="--", marker="s", markersize=4,
                 label=second_label or "secondary")
        ax2.set_ylabel(second_label, color=PALETTE_WARM)
        ax2.tick_params(axis="y", colors=PALETTE_WARM)
        ax2.grid(False)
        lines1, labels1 = ax.get_legend_handles_labels()
        lines2, labels2 = ax2.get_legend_handles_labels()
        ax.legend(lines1 + lines2, labels1 + labels2, loc="upper left", frameon=False)
    ax.set_title(title, pad=14)
    ax.set_xlabel(xlabel)
    ax.set_ylabel(ylabel)
    fig.autofmt_xdate(rotation=20)
    return _save_chart(
        fig, chart_id, title, "line",
        {"x": list(map(str, xs)), "y": ys, "xlabel": xlabel, "ylabel": ylabel,
         "second_y": list(second_y) if second_y is not None else None,
         "second_label": second_label},
        sources, caption,
    )


def render_bar(
    categories: Sequence[Any],
    values: Sequence[float],
    title: str,
    xlabel: str = "",
    ylabel: str = "",
    horizontal: bool = False,
    sources: Sequence[str] = (),
    caption: str = "",
    highlight_top: int = 0,
    show_values: bool = True,
) -> ChartRecord:
    _setup_theme()
    chart_id = _new_chart_id("bar")
    cats = list(map(str, categories))
    vals = list(values)
    n = len(cats)
    width_per = 0.55 if horizontal else 0.7
    fig_w = 8 if not horizontal else 7.5
    fig_h = max(3.0, 0.45 * n + 1.4) if horizontal else 4.4
    fig, ax = plt.subplots(figsize=(fig_w, fig_h))
    base_color = PALETTE_PRIMARY
    colors = [base_color] * n
    if highlight_top > 0:
        order = sorted(range(n), key=lambda i: vals[i], reverse=not horizontal)
        for rank, idx in enumerate(order[:highlight_top]):
            colors[idx] = PALETTE_DANGER if rank == 0 else PALETTE_WARM
    if horizontal:
        bars = ax.barh(cats, vals, color=colors, height=width_per, edgecolor="white")
        ax.set_xlabel(ylabel or "value")
        ax.set_ylabel(xlabel)
        ax.invert_yaxis()
        if show_values:
            xmax = max(vals) if vals else 1
            for bar, v in zip(bars, vals):
                ax.text(v + xmax * 0.01, bar.get_y() + bar.get_height() / 2,
                        _format_value(v), va="center", fontsize=10,
                        color="#374151")
    else:
        bars = ax.bar(cats, vals, color=colors, width=width_per, edgecolor="white")
        ax.set_xlabel(xlabel)
        ax.set_ylabel(ylabel)
        if show_values:
            ymax = max(vals) if vals else 1
            for bar, v in zip(bars, vals):
                ax.text(bar.get_x() + bar.get_width() / 2,
                        v + ymax * 0.01, _format_value(v),
                        ha="center", va="bottom", fontsize=10, color="#374151")
        if max(len(c) for c in cats) > 4:
            fig.autofmt_xdate(rotation=25)
    ax.set_title(title, pad=14)
    ax.grid(True, axis="x" if horizontal else "y", alpha=0.4)
    ax.grid(False, axis="y" if horizontal else "x")
    return _save_chart(
        fig, chart_id, title, "bar",
        {"categories": cats, "values": vals, "horizontal": horizontal,
         "highlight_top": highlight_top},
        sources, caption,
    )


def render_pie(
    categories: Sequence[Any],
    values: Sequence[float],
    title: str,
    sources: Sequence[str] = (),
    caption: str = "",
    donut: bool = True,
    highlight_top: int = 1,
) -> ChartRecord:
    _setup_theme()
    chart_id = _new_chart_id("pie")
    cats = list(map(str, categories))
    vals = list(values)
    fig, ax = plt.subplots(figsize=(6.5, 5.2))
    palette = PALETTE_SEQUENCE[: len(cats)] if cats else PALETTE_SEQUENCE
    if highlight_top > 0:
        order = sorted(range(len(vals)), key=lambda i: vals[i], reverse=True)
        for rank, idx in enumerate(order[:highlight_top]):
            palette[idx] = PALETTE_DANGER if rank == 0 else PALETTE_WARM
    explode = [0.04 if i in sorted(range(len(vals)), key=lambda j: vals[j],
               reverse=True)[:highlight_top] else 0 for i in range(len(vals))]
    wedges, texts, autotexts = ax.pie(
        vals, labels=cats, colors=palette,
        autopct=lambda p: f"{p:.1f}%" if p >= 3 else "",
        startangle=120, pctdistance=0.78, explode=explode,
        wedgeprops=dict(width=0.42 if donut else None,
                        edgecolor="white", linewidth=2),
        textprops=dict(fontsize=10, color="#1f2937"),
    )
    for t in autotexts:
        t.set_color("white"); t.set_fontweight("bold"); t.set_fontsize(10)
    ax.set_title(title, pad=12)
    ax.axis("equal")
    return _save_chart(
        fig, chart_id, title, "pie",
        {"categories": cats, "values": vals, "donut": donut,
         "highlight_top": highlight_top},
        sources, caption,
    )


def render_scatter(
    x: Sequence[float],
    y: Sequence[float],
    title: str,
    xlabel: str = "",
    ylabel: str = "",
    sources: Sequence[str] = (),
    caption: str = "",
    show_trend: bool = True,
    correlation: Optional[float] = None,
) -> ChartRecord:
    _setup_theme()
    chart_id = _new_chart_id("scatter")
    fig, ax = plt.subplots(figsize=(6.8, 5))
    xs = list(x); ys = list(y)
    ax.scatter(xs, ys, alpha=0.55, color=PALETTE_VIOLET, s=22,
               edgecolor="white", linewidth=0.5)
    if show_trend and len(xs) >= 2:
        try:
            import numpy as np
            coef = np.polyfit(xs, ys, 1)
            xline = np.linspace(min(xs), max(xs), 50)
            ax.plot(xline, coef[0]*xline + coef[1], color=PALETTE_DANGER,
                    linewidth=1.8, linestyle="--", label="OLS 趋势线")
            ax.legend(frameon=False, loc="best")
        except Exception:
            pass
    if correlation is not None:
        ax.text(0.02, 0.95, f"r = {correlation:.2f}",
                transform=ax.transAxes, fontsize=11, weight="bold",
                color="#111827",
                bbox=dict(boxstyle="round,pad=0.3", facecolor="#f3f4f6",
                          edgecolor="none"))
    ax.set_title(title, pad=14)
    ax.set_xlabel(xlabel); ax.set_ylabel(ylabel)
    return _save_chart(
        fig, chart_id, title, "scatter",
        {"x": xs, "y": ys, "xlabel": xlabel, "ylabel": ylabel,
         "correlation": correlation},
        sources, caption,
    )


def render_hist(
    values: Sequence[float],
    title: str,
    bins: int = 20,
    xlabel: str = "",
    ylabel: str = "频次",
    sources: Sequence[str] = (),
    caption: str = "",
) -> ChartRecord:
    _setup_theme()
    chart_id = _new_chart_id("hist")
    fig, ax = plt.subplots(figsize=(7, 4))
    sns.histplot(list(values), bins=bins, ax=ax, color=PALETTE_VIOLET,
                 edgecolor="white", kde=True, line_kws=dict(linewidth=1.6))
    ax.set_title(title, pad=12)
    ax.set_xlabel(xlabel); ax.set_ylabel(ylabel)
    return _save_chart(
        fig, chart_id, title, "hist",
        {"values": list(values), "bins": bins}, sources, caption,
    )


def render_heatmap(
    matrix: Sequence[Sequence[float]],
    row_labels: Sequence[str],
    col_labels: Sequence[str],
    title: str,
    sources: Sequence[str] = (),
    caption: str = "",
) -> ChartRecord:
    _setup_theme()
    chart_id = _new_chart_id("heat")
    fig, ax = plt.subplots(figsize=(6.5, 5))
    sns.heatmap(matrix, ax=ax, annot=True, fmt=".2f",
                xticklabels=list(col_labels), yticklabels=list(row_labels),
                cmap="RdBu_r", center=0, vmin=-1, vmax=1,
                cbar_kws=dict(shrink=0.8), linewidths=0.5, linecolor="white")
    ax.set_title(title, pad=12)
    plt.setp(ax.get_xticklabels(), rotation=30, ha="right")
    return _save_chart(
        fig, chart_id, title, "heatmap",
        {"matrix": [list(r) for r in matrix],
         "row_labels": list(row_labels), "col_labels": list(col_labels)},
        sources, caption,
    )


def render_grouped_bar(
    categories: Sequence[str],
    series: Dict[str, Sequence[float]],
    title: str,
    xlabel: str = "",
    ylabel: str = "",
    sources: Sequence[str] = (),
    caption: str = "",
    show_values: bool = True,
) -> ChartRecord:
    """Side-by-side grouped bars; useful for before/after or A/B comparisons."""
    _setup_theme()
    chart_id = _new_chart_id("gbar")
    fig, ax = plt.subplots(figsize=(8, 4.4))
    cats = list(categories)
    n_groups = len(cats); n_series = len(series)
    if n_groups == 0 or n_series == 0:
        plt.close(fig)
        raise ValueError("grouped bar requires categories and series")
    import numpy as np
    width = 0.8 / max(n_series, 1)
    base_x = np.arange(n_groups)
    palette = [PALETTE_PRIMARY, PALETTE_WARM, PALETTE_ACCENT, PALETTE_VIOLET, PALETTE_DANGER]
    for i, (label, vals) in enumerate(series.items()):
        offset = (i - (n_series - 1) / 2) * width
        bars = ax.bar(base_x + offset, list(vals), width=width * 0.96,
                      color=palette[i % len(palette)], label=label,
                      edgecolor="white")
        if show_values:
            ymax = max((max(v) for v in series.values()), default=1)
            for bar, v in zip(bars, vals):
                ax.text(bar.get_x() + bar.get_width() / 2,
                        v + ymax * 0.01, _format_value(v),
                        ha="center", va="bottom", fontsize=9, color="#374151")
    ax.set_xticks(base_x); ax.set_xticklabels(cats)
    ax.set_title(title, pad=14)
    ax.set_xlabel(xlabel); ax.set_ylabel(ylabel)
    ax.legend(frameon=False)
    ax.grid(True, axis="y", alpha=0.4); ax.grid(False, axis="x")
    return _save_chart(
        fig, chart_id, title, "grouped_bar",
        {"categories": cats, "series": {k: list(v) for k, v in series.items()}},
        sources, caption,
    )


def render_stacked_area(
    x: Sequence[Any],
    series: Dict[str, Sequence[float]],
    title: str,
    xlabel: str = "",
    ylabel: str = "",
    sources: Sequence[str] = (),
    caption: str = "",
) -> ChartRecord:
    """Stacked area for composition over time."""
    _setup_theme()
    chart_id = _new_chart_id("area")
    fig, ax = plt.subplots(figsize=(8, 4.4))
    xs = list(x)
    labels = list(series.keys())
    ys = [list(series[k]) for k in labels]
    palette = PALETTE_SEQUENCE[: len(labels)]
    ax.stackplot(xs, *ys, labels=labels, colors=palette, alpha=0.9)
    ax.set_title(title, pad=14)
    ax.set_xlabel(xlabel); ax.set_ylabel(ylabel)
    ax.legend(loc="upper left", frameon=False, fontsize=9)
    ax.margins(x=0)
    fig.autofmt_xdate(rotation=20)
    return _save_chart(
        fig, chart_id, title, "stacked_area",
        {"x": list(map(str, xs)),
         "series": {k: list(v) for k, v in series.items()}},
        sources, caption,
    )


# ===== MCP tool wrappers =====================================================

def _ok(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": text}]}


def _err(text: str) -> Dict[str, Any]:
    return {"content": [{"type": "text", "text": f"ERROR: {text}"}], "isError": True}


def _split(value: Optional[str]) -> List[str]:
    if not value:
        return []
    return [s.strip() for s in str(value).split(",") if s.strip()]


def _floats(value: Optional[str]) -> List[float]:
    out: List[float] = []
    for raw in _split(value):
        try:
            out.append(float(raw))
        except Exception:
            continue
    return out


def _series(value: Optional[str]) -> Dict[str, List[float]]:
    """Parse multi-series input: 'label1:1,2,3;label2:4,5,6'."""
    out: Dict[str, List[float]] = {}
    if not value:
        return out
    for group in str(value).split(";"):
        group = group.strip()
        if not group or ":" not in group:
            continue
        label, _, raw = group.partition(":")
        label = label.strip()
        if not label:
            continue
        out[label] = _floats(raw)
    return out


def _matrix(value: Optional[str]) -> List[List[float]]:
    """Parse a numeric matrix: rows separated by ';', values by ','."""
    rows: List[List[float]] = []
    if not value:
        return rows
    for row in str(value).split(";"):
        if row.strip():
            rows.append(_floats(row))
    return rows


@tool(
    "plot_line",
    "Render a line chart and persist PNG + JSON. x/y comma-separated values.",
    {"x": str, "y": str, "title": str, "xlabel": str, "ylabel": str,
     "sources": str, "caption": str},
)
async def plot_line_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    x = _split(args.get("x")); y = _floats(args.get("y"))
    if not x or len(x) != len(y):
        return _err("x and y must be same-length comma-separated lists")
    rec = render_line(
        x=x, y=y, title=args.get("title") or "Line",
        xlabel=args.get("xlabel") or "", ylabel=args.get("ylabel") or "",
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_bar",
    "Render a bar chart. Pass categories,values as comma-separated lists.",
    {"categories": str, "values": str, "title": str, "xlabel": str,
     "ylabel": str, "horizontal": bool, "sources": str, "caption": str,
     "highlight_top": int},
)
async def plot_bar_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    cats = _split(args.get("categories")); vals = _floats(args.get("values"))
    if not cats or len(cats) != len(vals):
        return _err("categories and values must be same-length lists")
    rec = render_bar(
        categories=cats, values=vals, title=args.get("title") or "Bar",
        xlabel=args.get("xlabel") or "", ylabel=args.get("ylabel") or "",
        horizontal=bool(args.get("horizontal")),
        highlight_top=int(args.get("highlight_top") or 0),
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_pie",
    "Render a pie/donut chart.",
    {"categories": str, "values": str, "title": str, "sources": str,
     "caption": str, "donut": bool},
)
async def plot_pie_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    cats = _split(args.get("categories")); vals = _floats(args.get("values"))
    if not cats or len(cats) != len(vals):
        return _err("categories and values must be same-length lists")
    rec = render_pie(
        categories=cats, values=vals, title=args.get("title") or "Share",
        donut=bool(args.get("donut", True)),
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_scatter",
    "Render a scatter plot with optional OLS trend line.",
    {"x": str, "y": str, "title": str, "xlabel": str, "ylabel": str,
     "sources": str, "caption": str, "correlation": float},
)
async def plot_scatter_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    x = _floats(args.get("x")); y = _floats(args.get("y"))
    if not x or len(x) != len(y):
        return _err("x and y must be same-length numeric lists")
    rec = render_scatter(
        x=x, y=y, title=args.get("title") or "Scatter",
        xlabel=args.get("xlabel") or "", ylabel=args.get("ylabel") or "",
        correlation=args.get("correlation"),
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_hist",
    "Render a histogram with KDE overlay.",
    {"values": str, "title": str, "bins": int, "xlabel": str,
     "sources": str, "caption": str},
)
async def plot_hist_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    vals = _floats(args.get("values"))
    if not vals:
        return _err("values must be a comma-separated numeric list")
    rec = render_hist(
        values=vals, title=args.get("title") or "Histogram",
        bins=int(args.get("bins") or 20), xlabel=args.get("xlabel") or "",
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_heatmap",
    "Render a heatmap (e.g. a correlation matrix). matrix: rows separated by ';', "
    "values by ',' (e.g. '1,0.5;0.5,1'). row_labels/col_labels comma-separated.",
    {"matrix": str, "row_labels": str, "col_labels": str, "title": str,
     "sources": str, "caption": str},
)
async def plot_heatmap_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    matrix = _matrix(args.get("matrix"))
    rows = _split(args.get("row_labels"))
    cols = _split(args.get("col_labels"))
    if not matrix:
        return _err("matrix must be rows of comma-separated numbers, rows split by ';'")
    if any(len(r) != len(matrix[0]) for r in matrix):
        return _err("all matrix rows must have the same length")
    if rows and len(rows) != len(matrix):
        return _err("row_labels count must match the number of rows")
    if cols and len(cols) != len(matrix[0]):
        return _err("col_labels count must match the number of columns")
    rec = render_heatmap(
        matrix=matrix,
        row_labels=rows or [str(i) for i in range(len(matrix))],
        col_labels=cols or [str(i) for i in range(len(matrix[0]))],
        title=args.get("title") or "Heatmap",
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_grouped_bar",
    "Render side-by-side grouped bars (before/after, A/B). categories comma-separated; "
    "series as 'label1:1,2,3;label2:4,5,6' (each series same length as categories).",
    {"categories": str, "series": str, "title": str, "xlabel": str,
     "ylabel": str, "sources": str, "caption": str, "show_values": bool},
)
async def plot_grouped_bar_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    cats = _split(args.get("categories"))
    series = _series(args.get("series"))
    if not cats or not series:
        return _err("categories and series are required (series: 'label:1,2;label2:3,4')")
    if any(len(vals) != len(cats) for vals in series.values()):
        return _err("each series must have the same length as categories")
    rec = render_grouped_bar(
        categories=cats, series=series, title=args.get("title") or "Grouped Bar",
        xlabel=args.get("xlabel") or "", ylabel=args.get("ylabel") or "",
        show_values=bool(args.get("show_values", True)),
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


@tool(
    "plot_stacked_area",
    "Render a stacked area chart for composition over time. x comma-separated; "
    "series as 'label1:1,2,3;label2:4,5,6' (each series same length as x).",
    {"x": str, "series": str, "title": str, "xlabel": str, "ylabel": str,
     "sources": str, "caption": str},
)
async def plot_stacked_area_tool(args: Dict[str, Any]) -> Dict[str, Any]:
    xs = _split(args.get("x"))
    series = _series(args.get("series"))
    if not xs or not series:
        return _err("x and series are required (series: 'label:1,2;label2:3,4')")
    if any(len(vals) != len(xs) for vals in series.values()):
        return _err("each series must have the same length as x")
    rec = render_stacked_area(
        x=xs, series=series, title=args.get("title") or "Stacked Area",
        xlabel=args.get("xlabel") or "", ylabel=args.get("ylabel") or "",
        sources=_split(args.get("sources")), caption=args.get("caption") or "",
    )
    return _ok(json.dumps(rec.to_dict(), ensure_ascii=False))


CHART_TOOLS = [
    plot_line_tool,
    plot_bar_tool,
    plot_pie_tool,
    plot_scatter_tool,
    plot_hist_tool,
    plot_heatmap_tool,
    plot_grouped_bar_tool,
    plot_stacked_area_tool,
]
