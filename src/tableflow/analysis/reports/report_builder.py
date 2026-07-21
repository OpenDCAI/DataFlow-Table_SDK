"""Render a question-led Markdown analysis report.

Reports are produced only for the deep route.  Their sections follow the
user's question and the model's key findings instead of a fixed insight
taxonomy.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class ReportContext:
    flag: str
    title: str
    goal: str
    answer: str
    summary: str
    response_language: str
    question_answers: List[Dict[str, Any]]
    key_findings: List[Dict[str, Any]]
    supporting_details: List[str]
    recommendations: List[str]
    limitations: List[str]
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
    for path in sorted(charts_dir.glob("*.json")):
        if path.name == "citations.json":
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        chart_id = record.get("chart_id") or path.stem
        record.setdefault("image_path", str(path.with_suffix(".png")))
        out[str(chart_id)] = record
    return out


def _load_citations(charts_dir: Path) -> List[Dict[str, Any]]:
    path = charts_dir / "citations.json"
    if not path.exists():
        return []
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    return list(payload.get("records") or [])


def _legacy_findings(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [
        {
            "title": f"关键发现 {index}",
            "finding": str(text),
            "evidence": [],
            "sources": [],
            "confidence": "medium",
        }
        for index, text in enumerate(result.get("synthesized_insights") or [], 1)
    ]


def load_context(savedir: str, charts_dir: Optional[str] = None) -> ReportContext:
    save_path = Path(savedir)
    result = json.loads((save_path / "result.json").read_text(encoding="utf-8"))
    meta = result.get("meta") or {}
    private = result.get("_meta") or {}
    response_language = str(private.get("response_language") or "zh-CN")
    chart_path = Path(charts_dir) if charts_dir else save_path / "charts"
    findings = result.get("key_findings") or _legacy_findings(result)
    return ReportContext(
        flag=str(private.get("flag") or save_path.name),
        title=str(
            meta.get("title")
            or meta.get("classifier_cn")
            or private.get("flag")
            or ("数据分析" if response_language == "zh-CN" else "Data Analysis")
        ),
        goal=str(meta.get("goal") or meta.get("question") or ""),
        answer=str(result.get("answer") or result.get("summary") or ""),
        summary=str(result.get("summary") or ""),
        response_language=response_language,
        question_answers=list(result.get("question_answers") or []),
        key_findings=list(findings),
        supporting_details=list(result.get("supporting_details") or []),
        recommendations=list(result.get("recommendations") or []),
        limitations=list(result.get("limitations") or []),
        appendix=result.get("detailed_appendix") or {},
        citations=_load_citations(chart_path),
        charts=_load_charts(chart_path),
        inputs=list(private.get("inputs") or []),
        artifacts=private.get("artifacts") or {},
        meta=meta,
    )


def _citation_for(finding: str, citations: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    normalized = finding.strip()
    for citation in citations:
        candidate = str(citation.get("insight") or "").strip()
        if candidate == normalized or (normalized[:48] and normalized[:48] in candidate):
            return citation
    return None


class ChartRegistry:
    def __init__(self, response_language: str = "zh-CN") -> None:
        self.order: List[str] = []
        self.rendered: set[str] = set()
        self.zh = response_language == "zh-CN"

    def render(self, chart_id: str, record: Dict[str, Any]) -> List[str]:
        if chart_id not in self.order:
            self.order.append(chart_id)
        number = self.order.index(chart_id) + 1
        title = str(record.get("title") or chart_id)
        if chart_id in self.rendered:
            return [
                (f"> 见 [图 {number} · {title}](#chart-{chart_id})" if self.zh else f"> See [Figure {number} · {title}](#chart-{chart_id})"),
                "",
            ]
        self.rendered.add(chart_id)
        image_path = Path(str(record.get("image_path") or "")).name
        caption = str(record.get("caption") or "")
        suffix = f" · {caption}" if caption else ""
        return [
            f'<a id="chart-{chart_id}"></a>',
            f"![{title}](charts/{image_path})",
            (f"<sub>图 {number}：{title}{suffix}</sub>" if self.zh else f"<sub>Figure {number}: {title}{suffix}</sub>"),
            "",
        ]

    def index(self, charts: Dict[str, Dict[str, Any]]) -> List[str]:
        if not self.order:
            return []
        lines = ["## 图表索引" if self.zh else "## Figure index", ""]
        for number, chart_id in enumerate(self.order, 1):
            title = charts.get(chart_id, {}).get("title") or chart_id
            lines.append(
                f"- [图 {number} · {title}](#chart-{chart_id})"
                if self.zh
                else f"- [Figure {number} · {title}](#chart-{chart_id})"
            )
        lines.append("")
        return lines


def _evidence_block(
    finding: Dict[str, Any],
    citation: Optional[Dict[str, Any]],
    charts: Dict[str, Dict[str, Any]],
    registry: ChartRegistry,
    response_language: str = "zh-CN",
) -> List[str]:
    zh = response_language == "zh-CN"
    lines: List[str] = []
    evidence = [str(item) for item in finding.get("evidence") or []]
    sources = [str(item) for item in finding.get("sources") or []]
    confidence = str(finding.get("confidence") or "medium")
    if evidence:
        lines.append("**依据**" if zh else "**Evidence**")
        lines.extend(f"- {item}" for item in evidence)
        lines.append("")
    meta_bits = []
    if sources:
        meta_bits.append(("数据源 " if zh else "Sources ") + ", ".join(f"`{source}`" for source in sources))
    if confidence:
        confidence_labels = {"high": "高", "medium": "中", "low": "低"}
        meta_bits.append(
            f"置信度 {confidence_labels.get(confidence, confidence)}"
            if zh
            else f"Confidence {confidence}"
        )
    if citation:
        method = citation.get("method")
        if method:
            meta_bits.append(f"方法 {method}" if zh else f"Method {method}")
        for chart_id in citation.get("chart_ids") or []:
            record = charts.get(str(chart_id))
            if record:
                lines.extend(registry.render(str(chart_id), record))
    if meta_bits:
        lines.append("> " + " · ".join(meta_bits))
        lines.append("")
    return lines


def _inputs_table(
    inputs: List[Dict[str, Any]], response_language: str = "zh-CN"
) -> List[str]:
    if not inputs:
        return []
    lines = (
        ["## 使用的数据", "", "| 文件 | 类型 | 大小 |", "|---|---:|---:|"]
        if response_language == "zh-CN"
        else ["## Data used", "", "| File | Type | Size |", "|---|---:|---:|"]
    )
    for item in inputs:
        size_kb = round(float(item.get("size_bytes") or 0) / 1024, 1)
        lines.append(
            f"| `{item.get('name', '')}` | {item.get('category', '')} | {size_kb} KB |"
        )
    lines.append("")
    return lines


def _run_metadata(ctx: ReportContext) -> List[str]:
    if not ctx.artifacts:
        return []
    route = ctx.artifacts.get("route") or {}
    zh = ctx.response_language == "zh-CN"
    lines = ["## 分析说明" if zh else "## Analysis notes", ""]
    if route.get("execution_mode"):
        labels = {
            "quick": "快速分析",
            "standard": "标准分析",
            "expanded": "扩展分析",
        }
        value = route["execution_mode"]
        lines.append(
            f"- 分析方式：{labels.get(value, value)}"
            if zh
            else f"- Analysis depth: {value}"
        )
    if ctx.artifacts.get("duration_ms"):
        seconds = round(ctx.artifacts["duration_ms"] / 1000, 1)
        lines.append(f"- 分析耗时：{seconds} 秒" if zh else f"- Analysis time: {seconds} seconds")
    lines.append("")
    return lines


def render_markdown(ctx: ReportContext) -> str:
    registry = ChartRegistry(ctx.response_language)
    zh = ctx.response_language == "zh-CN"
    lines: List[str] = [
        f"# 数据分析报告 · {ctx.title}" if zh else f"# Data Analysis Report · {ctx.title}",
        "",
    ]
    if ctx.goal:
        lines.extend([f"> **用户问题**：{ctx.goal}" if zh else f"> **User question**: {ctx.goal}", ""])

    lines.extend(["## 结论先行" if zh else "## Executive answer", "", ctx.answer or ctx.summary, ""])

    if ctx.question_answers:
        lines.extend(["## 逐问回答" if zh else "## Answers by question", ""])
        for index, item in enumerate(ctx.question_answers, 1):
            lines.extend([f"### {index}. {item.get('question', '')}", "", str(item.get("answer") or ""), ""])
            evidence = item.get("evidence") or []
            if evidence:
                lines.append("**依据**" if zh else "**Evidence**")
                lines.extend(f"- {value}" for value in evidence)
                lines.append("")
            if item.get("limitation"):
                label = "限制" if zh else "Limitation"
                lines.extend([f"> **{label}**: {item['limitation']}", ""])

    if ctx.key_findings:
        lines.extend(["## 关键发现" if zh else "## Key findings", ""])
        for index, finding in enumerate(ctx.key_findings, 1):
            title = str(finding.get("title") or f"发现 {index}")
            claim = str(finding.get("finding") or "")
            lines.extend([f"### {index}. {title}", "", claim, ""])
            citation = _citation_for(claim, ctx.citations)
            lines.extend(
                _evidence_block(
                    finding,
                    citation,
                    ctx.charts,
                    registry,
                    ctx.response_language,
                )
            )

    if ctx.supporting_details:
        lines.extend(["## 补充说明" if zh else "## Supporting details", ""])
        lines.extend(f"- {item}" for item in ctx.supporting_details)
        lines.append("")

    cross_findings = ctx.appendix.get("cross_findings") or []
    if cross_findings:
        lines.extend(["## 跨数据源核验" if zh else "## Cross-source validation", ""])
        lines.extend(f"- {item}" for item in cross_findings)
        lines.append("")

    image_findings = ctx.appendix.get("image_findings") or []
    if image_findings:
        lines.extend(["## 图片与文档证据" if zh else "## Image and document evidence", ""])
        lines.extend(f"- {item}" for item in image_findings)
        lines.append("")

    if ctx.recommendations:
        lines.extend(["## 建议" if zh else "## Recommendations", ""])
        lines.extend(f"- {item}" for item in ctx.recommendations)
        lines.append("")

    if ctx.limitations:
        lines.extend(["## 边界与限制" if zh else "## Limitations", ""])
        lines.extend(f"- {item}" for item in ctx.limitations)
        lines.append("")

    per_source = ctx.appendix.get("per_source") or {}
    if per_source:
        lines.extend(["## 数据源贡献" if zh else "## Source contributions", ""])
        for name, item in per_source.items():
            lines.append(f"### `{name}`")
            lines.append("")
            if item.get("summary"):
                lines.extend([str(item["summary"]), ""])
            source_findings = item.get("findings") or item.get("insights") or []
            lines.extend(f"- {value}" for value in source_findings)
            if source_findings:
                lines.append("")

    lines.extend(_inputs_table(ctx.inputs, ctx.response_language))
    lines.extend(_run_metadata(ctx))
    lines.extend(registry.index(ctx.charts))
    return "\n".join(lines).rstrip() + "\n"


def build_report(
    savedir: str,
    charts_dir: Optional[str] = None,
    out_path: Optional[str] = None,
) -> str:
    context = load_context(savedir, charts_dir)
    target = Path(out_path or Path(savedir) / "report.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_markdown(context), encoding="utf-8")
    return str(target)


def main() -> None:  # pragma: no cover
    import argparse

    parser = argparse.ArgumentParser(description="Build an adaptive analysis report")
    parser.add_argument("--savedir", required=True)
    parser.add_argument("--charts-dir", default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()
    print(build_report(args.savedir, args.charts_dir, args.out))


if __name__ == "__main__":  # pragma: no cover
    main()
