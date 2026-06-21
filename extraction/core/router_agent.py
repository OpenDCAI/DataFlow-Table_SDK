from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Dict, Any


class QueryComplexity(str, Enum):
    SIMPLE = "simple"
    MEDIUM = "medium"
    COMPLEX = "complex"


class RoutingPath(str, Enum):
    FAST = "fast"
    STANDARD = "standard"
    FULL = "full"


@dataclass
class RoutingDecision:
    path: RoutingPath
    complexity: QueryComplexity
    confidence: float
    reasoning: str
    skip_full_schema_retrieval: bool = False
    use_multi_candidate: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "path": self.path.value,
            "complexity": self.complexity.value,
            "confidence": self.confidence,
            "reasoning": self.reasoning,
            "skip_full_schema_retrieval": self.skip_full_schema_retrieval,
            "use_multi_candidate": self.use_multi_candidate,
        }


class RouterAgent:
    SIMPLE_KEYWORDS = {
        "distinct", "unique", "count", "list", "show", "display", "return",
        "多少", "几个", "列出", "显示", "查看", "查询",
    }
    MEDIUM_KEYWORDS = {
        "group", "sum", "avg", "max", "min", "order by", "top", "join",
        "统计", "汇总", "分组", "排序", "前几", "关联",
    }
    COMPLEX_KEYWORDS = {
        "compare", "trend", "ratio", "growth", "window", "recursive",
        "同比", "环比", "趋势", "占比", "窗口", "递归",
    }

    def route(self, question: str, datasource_count: int = 1) -> RoutingDecision:
        q_lower = (question or "").lower()
        simple_hits = sum(1 for kw in self.SIMPLE_KEYWORDS if kw in q_lower)
        medium_hits = sum(1 for kw in self.MEDIUM_KEYWORDS if kw in q_lower)
        complex_hits = sum(1 for kw in self.COMPLEX_KEYWORDS if kw in q_lower)
        has_multi_conditions = bool(re.search(r"(and|or|并且|或者|，|；)", q_lower))

        score = (
            simple_hits * -1
            + medium_hits * 1
            + complex_hits * 2
            + (1 if datasource_count > 1 else 0)
            + (1 if has_multi_conditions else 0)
        )

        if datasource_count > 1 or score >= 3:
            return RoutingDecision(
                path=RoutingPath.FULL,
                complexity=QueryComplexity.COMPLEX,
                confidence=0.8,
                reasoning="Multi-source or complex analytical query detected.",
                use_multi_candidate=True,
            )
        if score <= 0:
            return RoutingDecision(
                path=RoutingPath.FAST,
                complexity=QueryComplexity.SIMPLE,
                confidence=0.85,
                reasoning="Simple retrieval query detected.",
                skip_full_schema_retrieval=True,
            )
        return RoutingDecision(
            path=RoutingPath.STANDARD,
            complexity=QueryComplexity.MEDIUM,
            confidence=0.7,
            reasoning="Moderate query complexity detected.",
        )

