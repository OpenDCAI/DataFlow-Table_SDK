"""Visualization services.

Two lanes share this package:
- fast preview APIs: deterministic table preview, recommendations, and manual
  chart rendering with no LLM call;
- conversation visualization: optional LLM chart planning followed by the same
  deterministic PNG/JSON renderer.
"""

from .conversation import plan_chart_with_llm
from .advanced import (
    SUPPORTED_ADVANCED_CHART_TYPES,
    render_echarts_visualization,
)
from .service import (
    VisualizationError,
    build_preview,
    recommend_charts,
    render_chart,
)

__all__ = [
    "VisualizationError",
    "SUPPORTED_ADVANCED_CHART_TYPES",
    "build_preview",
    "plan_chart_with_llm",
    "recommend_charts",
    "render_echarts_visualization",
    "render_chart",
]
