import json
from pathlib import Path

from tableflow.analysis.reports.report_builder import build_report


def test_report_is_organized_around_the_user_question(tmp_path: Path) -> None:
    result = {
        "response_type": "analysis_report",
        "answer": "企业客户是收入增长的主要来源，但续费率存在下滑风险。",
        "summary": "增长来自企业客户。",
        "key_findings": [
            {
                "title": "收入增长来自哪里",
                "finding": "企业客户贡献了 62% 的收入增量。",
                "evidence": ["按客户类型汇总收入增量"],
                "sources": ["sales.csv"],
                "confidence": "high",
            }
        ],
        "supporting_details": ["华东区贡献最大。"],
        "recommendations": ["优先检查企业客户续费漏斗。"],
        "limitations": ["数据未包含合同折扣。"],
        "synthesized_insights": ["企业客户贡献了 62% 的收入增量。"],
        "raw_insights": [],
        "detailed_appendix": {
            "analysis_plan": ["汇总客户收入"],
            "per_source": {
                "sales.csv": {
                    "summary": "收入与客户类型明细",
                    "findings": ["企业客户贡献较高"],
                    "evidence": ["groupby_agg"],
                }
            },
            "image_findings": [],
            "cross_findings": [],
        },
        "meta": {"goal": "收入增长来自哪里，风险是什么？"},
        "_meta": {
            "flag": "sales",
            "inputs": [
                {
                    "name": "sales.csv",
                    "category": "tabular",
                    "size_bytes": 1024,
                }
            ],
            "artifacts": {
                "duration_ms": 1234,
                "tool_call_count": 3,
                "num_turns": 2,
                "route": {"mode": "deep"},
            },
        },
    }
    (tmp_path / "result.json").write_text(
        json.dumps(result, ensure_ascii=False), encoding="utf-8"
    )

    report_path = Path(build_report(str(tmp_path)))
    markdown = report_path.read_text(encoding="utf-8")

    assert "## 结论先行" in markdown
    assert "### 1. 收入增长来自哪里" in markdown
    assert "## 建议" in markdown
    assert "## 边界与限制" in markdown
    assert "Trend" not in markdown
    assert "Extreme" not in markdown
    assert "工具调用" not in markdown
    assert "Agent 回合" not in markdown


def test_english_report_keeps_all_report_labels_in_english(tmp_path: Path) -> None:
    result = {
        "response_type": "analysis_report",
        "answer": "The East region has the strongest verified demand proxy.",
        "summary": "East leads on the selected proxy.",
        "question_answers": [
            {
                "question": "Which region performs best?",
                "answer": "East ranks first by review activity.",
                "evidence": ["Grouped review_count by region"],
                "limitation": "Review activity is a proxy, not revenue.",
            }
        ],
        "key_findings": [],
        "supporting_details": [],
        "recommendations": [],
        "limitations": ["Revenue is unavailable."],
        "synthesized_insights": [],
        "raw_insights": [],
        "detailed_appendix": {
            "analysis_plan": [],
            "per_source": {},
            "image_findings": [],
            "cross_findings": [],
        },
        "meta": {"goal": "Which region performs best?"},
        "_meta": {
            "flag": "listings",
            "response_language": "en",
            "inputs": [],
            "artifacts": {"route": {"execution_mode": "standard"}},
        },
    }
    (tmp_path / "result.json").write_text(json.dumps(result), encoding="utf-8")

    markdown = Path(build_report(str(tmp_path))).read_text(encoding="utf-8")

    assert "# Data Analysis Report" in markdown
    assert "## Executive answer" in markdown
    assert "## Answers by question" in markdown
    assert "## Limitations" in markdown
    assert "用户问题" not in markdown
