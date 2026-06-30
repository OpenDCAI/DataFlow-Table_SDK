"""Render result.json + charts/ + citations into a polished markdown report.

Structure (when output_mode = report):

  1. Title
  2. 关键结论卡片 / KPI 行 (TL;DR)
  3. 执行摘要
  4. 各分析章节 — 一个 prefix 一个 H2，单条结论不再编号；多条按粗体子标题分。
  5. 数据源汇总
  6. 跨数据源发现 / 图片证据
  7. 输入文件清单
  8. 运行元信息
  9. 引用索引

The structure is driven by `result.detailed_appendix.report` if present so the
orchestrator can shape narrative without code changes.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

INSIGHT_PREFIXES = ("Trend", "Comparison", "Extreme", "Attribution")
PREFIX_LABEL_CN = {
    "Trend": "趋势",
    "Comparison": "对比",
    "Extreme": "极值",
    "Attribution": "归因",
}
PREFIX_LEAD = {
    "Trend": "📈",
    "Comparison": "⚖️",
    "Extreme": "🚩",
    "Attribution": "🧭",
}


@dataclass
class ReportContext:
    flag: str
    title: str
    goal: str
    summary: str
    insights: List[str]
    raw_insights: List[str]
    appendix: Dict[str, Any]
    citations: List[Dict[str, Any]]
    charts: Dict[str, Dict[str, Any]]
    inputs: List[Dict[str, Any]]
    artifacts: Dict[str, Any]
    meta: Dict[str, Any]


def _load_charts(charts_dir: Path) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    if not charts_dir.exists():
        return out
    for jp in sorted(charts_dir.glob("*.json")):
        if jp.name == "citations.json":
            continue
        try:
            with open(jp, "r", encoding="utf-8") as fh:
                rec = json.load(fh)
        except Exception:
            continue
        cid = rec.get("chart_id") or jp.stem
        rec.setdefault("image_path", str(jp.with_suffix(".png")))
        out[cid] = rec
    return out


def _load_citations(charts_dir: Path) -> List[Dict[str, Any]]:
    cp = charts_dir / "citations.json"
    if not cp.exists():
        return []
    try:
        with open(cp, "r", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return []
    return list(payload.get("records", []))


def load_context(savedir: str, charts_dir: Optional[str] = None) -> ReportContext:
    save_path = Path(savedir)
    with open(save_path / "result.json", "r", encoding="utf-8") as fh:
        result = json.load(fh)
    meta = result.get("meta") or {}
    private = result.get("_meta") or {}
    cd = Path(charts_dir) if charts_dir else save_path / "charts"
    return ReportContext(
        flag=private.get("flag", save_path.name),
        title=meta.get("title") or meta.get("classifier_cn") or private.get("flag", "Insight Report"),
        goal=meta.get("goal", ""),
        summary=result.get("summary", ""),
        insights=list(result.get("synthesized_insights", [])),
        raw_insights=list(result.get("raw_insights", [])),
        appendix=result.get("detailed_appendix", {}) or {},
        citations=_load_citations(cd),
        charts=_load_charts(cd),
        inputs=list(private.get("inputs", [])),
        artifacts=private.get("artifacts", {}) or {},
        meta=meta,
    )


def _split_insight(text: str) -> Tuple[str, str]:
    for pref in INSIGHT_PREFIXES:
        if text.startswith(pref + ":"):
            return pref, text[len(pref) + 1:].strip()
        if text.startswith(pref + "："):
            return pref, text[len(pref) + 1:].strip()
    return "", text.strip()


def _citation_for(insight: str, citations: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    norm = insight.strip()
    for c in citations:
        if c.get("insight", "").strip() == norm:
            return c
    head = norm.split(":", 1)[-1][:40].strip()
    if head:
        for c in citations:
            if head and head in c.get("insight", ""):
                return c
    return None


def _img_md(image_path: str, caption: str = "") -> str:
    rel = Path(image_path).name
    alt = caption or "chart"
    return f"![{alt}](charts/{rel})"


class ChartRegistry:
    """Number charts on first sight, then emit text-only references later.

    First reference inlines the PNG with an HTML anchor and a numbered caption.
    Subsequent references render as a single line `（见图 N · <title>）` so a
    chart cited by N insights is rendered exactly once.
    """

    def __init__(self) -> None:
        self._order: List[str] = []
        self._meta: Dict[str, Dict[str, Any]] = {}

    def _ensure(self, cid: str, rec: Dict[str, Any]) -> int:
        if cid not in self._meta:
            self._order.append(cid)
            self._meta[cid] = {
                "rec": rec,
                "number": len(self._order),
                "rendered": False,
            }
        return self._meta[cid]["number"]

    def render(self, cid: str, rec: Dict[str, Any]) -> List[str]:
        number = self._ensure(cid, rec)
        entry = self._meta[cid]
        title = rec.get("title", cid)
        caption = rec.get("caption") or ""
        if not entry["rendered"]:
            entry["rendered"] = True
            return [
                "",
                f'<a id="chart-{cid}"></a>',
                _img_md(rec["image_path"], title),
                f"<sub>图 {number}：{title}{(' · ' + caption) if caption else ''}</sub>",
            ]
        return [f"> 见 [图 {number} · {title}](#chart-{cid})"]

    def index(self) -> List[str]:
        if not self._order:
            return []
        lines = ["## 📊 图表索引", ""]
        for cid in self._order:
            entry = self._meta[cid]
            rec = entry["rec"]
            title = rec.get("title", cid)
            caption = rec.get("caption") or ""
            line = f"- 图 {entry['number']} · [{title}](#chart-{cid})"
            if caption:
                line += f" — {caption}"
            lines.append(line)
        lines.append("")
        return lines


def _format_evidence_block(
    citation: Optional[Dict[str, Any]],
    charts: Dict[str, Dict[str, Any]],
    registry: Optional[ChartRegistry] = None,
) -> List[str]:
    if not citation:
        return []
    lines: List[str] = []
    chart_ids = citation.get("chart_ids", []) or []
    for cid in chart_ids:
        rec = charts.get(cid)
        if not rec:
            continue
        if registry is not None:
            lines.extend(registry.render(cid, rec))
        else:
            title = rec.get("title", cid)
            caption = rec.get("caption") or ""
            lines.append("")
            lines.append(_img_md(rec["image_path"], title))
            lines.append(f"<sub>图：{title}{(' · ' + caption) if caption else ''}</sub>")
    sources = citation.get("sources") or []
    method = citation.get("method") or ""
    confidence = citation.get("confidence") or ""
    tool_calls = citation.get("tool_calls") or []
    detail_bits: List[str] = []
    if sources:
        detail_bits.append("数据来源 " + ", ".join(f"`{s}`" for s in sources))
    if method:
        detail_bits.append(f"方法 {method}")
    if tool_calls:
        detail_bits.append("工具 " + ", ".join(f"`{t}`" for t in tool_calls))
    if confidence:
        bd = citation.get("confidence_breakdown") or []
        score = citation.get("confidence_score")
        score_part = f" ({score}/5)" if score is not None and score != 0 else ""
        if bd:
            detail_bits.append(
                f"置信度 **{confidence}**{score_part}：{' / '.join(bd)}"
            )
        else:
            detail_bits.append(f"置信度 **{confidence}**{score_part}")
    if detail_bits:
        lines.append("")
        lines.append("> " + "  · ".join(detail_bits))
    return lines


def _render_insight_item(
    insight: str,
    citation: Optional[Dict[str, Any]],
    charts: Dict[str, Dict[str, Any]],
    subtitle: Optional[str] = None,
    registry: Optional[ChartRegistry] = None,
) -> List[str]:
    _, body = _split_insight(insight)
    lines: List[str] = []
    if subtitle:
        lines.append(f"**{subtitle}**")
        lines.append("")
    lines.append(body)
    lines.extend(_format_evidence_block(citation, charts, registry))
    lines.append("")
    return lines


def _section_for_prefix(
    prefix: str,
    insights: Iterable[str],
    citations: List[Dict[str, Any]],
    charts: Dict[str, Dict[str, Any]],
    subtitles: Optional[Dict[str, str]] = None,
    registry: Optional[ChartRegistry] = None,
) -> List[str]:
    items = [t for t in insights if t.startswith(prefix + ":") or t.startswith(prefix + "：")]
    if not items:
        return []
    icon = PREFIX_LEAD.get(prefix, "")
    label = PREFIX_LABEL_CN.get(prefix, prefix)
    lines: List[str] = [f"## {icon} {prefix} · {label}", ""]
    if len(items) == 1:
        cit = _citation_for(items[0], citations)
        sub = (subtitles or {}).get(items[0])
        lines.extend(_render_insight_item(items[0], cit, charts, sub, registry))
    else:
        for item in items:
            cit = _citation_for(item, citations)
            sub = (subtitles or {}).get(item) or _split_insight(item)[1].split("，")[0][:30]
            lines.extend(_render_insight_item(item, cit, charts, sub, registry))
    return lines


def _per_source_section(appendix: Dict[str, Any]) -> List[str]:
    per_source = appendix.get("per_source") or {}
    if not per_source:
        return []
    lines: List[str] = ["## 📁 数据源汇总", ""]
    for name, info in per_source.items():
        lines.append(f"### `{name}`")
        summary = info.get("summary") if isinstance(info, dict) else None
        if summary:
            lines.append("")
            lines.append(summary)
        bullets = info.get("insights") if isinstance(info, dict) else None
        if bullets:
            lines.append("")
            for b in bullets:
                lines.append(f"- {b}")
        lines.append("")
    return lines


def _inputs_table(inputs: List[Dict[str, Any]]) -> List[str]:
    if not inputs:
        return []
    lines = ["## 🗂️ 输入文件清单", "", "| 文件 | 类型 | 大小 (KB) |", "| --- | --- | --- |"]
    for it in inputs:
        size_kb = round(int(it.get("size_bytes", 0)) / 1024, 1)
        lines.append(f"| `{it.get('name','')}` | {it.get('category','')} | {size_kb} |")
    lines.append("")
    return lines


def _run_metadata_section(ctx: ReportContext) -> List[str]:
    art = ctx.artifacts or {}
    lines = ["## ⚙️ 运行元信息", ""]
    lines.append(f"- Flag：`{ctx.flag}`")
    if ctx.meta.get("classifier_cn"):
        lines.append(f"- 行业：{ctx.meta.get('classifier_cn')}")
    if art.get("num_turns"):
        lines.append(f"- 对话轮数：{art['num_turns']}")
    if art.get("tool_call_count"):
        lines.append(f"- 工具调用次数：{art['tool_call_count']}")
    if art.get("cost_usd"):
        lines.append(f"- 成本：${art['cost_usd']:.4f}")
    if art.get("duration_ms"):
        lines.append(f"- 耗时：{round(art['duration_ms']/1000, 1)} 秒")
    if art.get("repaired"):
        lines.append("- 触发了 JSON repair")
    lines.append("")
    return lines


def _sources_index(citations: List[Dict[str, Any]]) -> List[str]:
    if not citations:
        return []
    lines = ["## 🔗 引用索引", ""]
    for idx, c in enumerate(citations, 1):
        line = f"{idx}. **{c.get('insight_type','')}**: {c.get('insight','')}"
        bits: List[str] = []
        if c.get("sources"):
            bits.append("源 " + ", ".join(c["sources"]))
        if c.get("chart_ids"):
            bits.append("图 " + ", ".join(c["chart_ids"]))
        if c.get("method"):
            bits.append(f"方法 {c['method']}")
        if bits:
            line += "  \n   " + " · ".join(bits)
        lines.append(line)
    lines.append("")
    return lines


def _kpi_strip(report_cfg: Dict[str, Any]) -> List[str]:
    kpis = report_cfg.get("kpis") or []
    if not kpis:
        return []
    cells = []
    for k in kpis:
        label = k.get("label", "")
        value = k.get("value", "")
        delta = k.get("delta") or ""
        cell = f"<td align='center'><b>{value}</b><br><sub>{label}"
        if delta:
            cell += f" · {delta}"
        cell += "</sub></td>"
        cells.append(cell)
    if not cells:
        return []
    return [
        "<table align='center'><tr>" + "".join(cells) + "</tr></table>",
        "",
    ]


def _tldr_block(report_cfg: Dict[str, Any]) -> List[str]:
    tldr = report_cfg.get("tldr") or []
    if not tldr:
        return []
    lines = ["## ✨ 核心结论 (TL;DR)", ""]
    for bullet in tldr:
        lines.append(f"- {bullet}")
    lines.append("")
    return lines


def _narrative_section(
    title: str,
    blocks: List[Dict[str, Any]],
    citations: List[Dict[str, Any]],
    charts: Dict[str, Dict[str, Any]],
    registry: Optional[ChartRegistry] = None,
) -> List[str]:
    if not blocks:
        return []
    lines: List[str] = [f"## {title}", ""]
    for block in blocks:
        heading = block.get("heading")
        if heading:
            lines.append(f"### {heading}")
            lines.append("")
        body = block.get("body")
        if body:
            lines.append(body)
            lines.append("")
        for ins in block.get("insights", []) or []:
            cit = _citation_for(ins, citations)
            _, txt = _split_insight(ins)
            lines.append(f"- {txt}")
            ev = _format_evidence_block(cit, charts, registry)
            if ev:
                lines.extend(ev)
        lines.append("")
    return lines


def render_markdown(ctx: ReportContext) -> str:
    registry = ChartRegistry()
    lines: List[str] = []
    lines.append(f"# 数据洞察报告 · {ctx.title}")
    lines.append("")
    if ctx.goal:
        lines.append(f"> **🎯 分析目标**：{ctx.goal}")
        lines.append("")

    report_cfg = (ctx.appendix.get("report") or {}) if isinstance(ctx.appendix, dict) else {}

    lines.extend(_kpi_strip(report_cfg))
    lines.extend(_tldr_block(report_cfg))

    if ctx.summary:
        lines.append("## 📝 执行摘要")
        lines.append("")
        lines.append(ctx.summary)
        lines.append("")

    drivers = report_cfg.get("drivers") or []
    impacts = report_cfg.get("impacts") or []
    if drivers:
        lines.extend(_narrative_section("🔍 增长驱动因素", drivers, ctx.citations, ctx.charts, registry))
    if impacts:
        lines.extend(_narrative_section("🌐 对行业发展的影响", impacts, ctx.citations, ctx.charts, registry))

    subtitles = report_cfg.get("insight_subtitles") or {}
    for prefix in INSIGHT_PREFIXES:
        lines.extend(_section_for_prefix(prefix, ctx.insights, ctx.citations, ctx.charts, subtitles, registry))

    cross = ctx.appendix.get("cross_findings") or []
    if cross:
        lines.append("## 🔁 跨数据源发现")
        lines.append("")
        for cf in cross:
            lines.append(f"- {cf}")
        lines.append("")

    images = ctx.appendix.get("image_findings") or []
    if images:
        lines.append("## 🖼️ 图片证据")
        lines.append("")
        for im in images:
            lines.append(f"- {im}")
        lines.append("")

    risks = report_cfg.get("risks") or []
    if risks:
        lines.append("## ⚠️ 风险与盲区")
        lines.append("")
        for r in risks:
            lines.append(f"- {r}")
        lines.append("")

    actions = report_cfg.get("recommendations") or []
    if actions:
        lines.append("## 🚀 行动建议")
        lines.append("")
        for r in actions:
            lines.append(f"- {r}")
        lines.append("")

    lines.extend(_per_source_section(ctx.appendix))
    lines.extend(_inputs_table(ctx.inputs))
    lines.extend(_run_metadata_section(ctx))
    lines.extend(registry.index())
    lines.extend(_sources_index(ctx.citations))
    return "\n".join(lines).rstrip() + "\n"


def build_report(savedir: str, charts_dir: Optional[str] = None,
                 out_path: Optional[str] = None) -> str:
    ctx = load_context(savedir, charts_dir)
    md = render_markdown(ctx)
    target = Path(out_path or Path(savedir) / "report.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(md, encoding="utf-8")
    return str(target)


def main() -> None:  # pragma: no cover
    import argparse
    p = argparse.ArgumentParser(description="Build a markdown report")
    p.add_argument("--savedir", required=True)
    p.add_argument("--charts-dir", default=None)
    p.add_argument("--out", default=None)
    args = p.parse_args()
    out = build_report(args.savedir, args.charts_dir, args.out)
    print(out)


if __name__ == "__main__":  # pragma: no cover
    main()
