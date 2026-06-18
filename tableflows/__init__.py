"""
TableFlows - 业务工作流模块

提供三个核心工作流：
- Extraction: 表格提取工作流
- Processing: 表格处理工作流
- Analysis: 数据分析洞察工作流

每个工作流包含：
- Runner: 工作流执行器
- Workflow: 工作流定义
- State: 工作流状态
"""

def __getattr__(name):
    if name in ("ProcessingRunner", "ProcessingResult", "ProcessingWorkflow", "TableState", "TableRequest"):
        from tableflows.processing import (
            ProcessingRunner,
            ProcessingResult,
            ProcessingWorkflow,
            TableState,
            TableRequest,
        )
        return locals()[name]

    if name in ("ExtractionRunner", "ExtractionResult", "ExtractionWorkflow", "ExtractionState", "ExtractionRequest"):
        from tableflows.extraction import (
            ExtractionRunner,
            ExtractionResult,
            ExtractionWorkflow,
            ExtractionState,
            ExtractionRequest,
        )
        return locals()[name]

    if name in ("AnalysisRunner", "AnalysisResult", "AnalysisConfig", "AnalysisWorkflow", "AnalysisState", "AnalysisRequest", "run_analysis"):
        from tableflows.analysis import (
            AnalysisRunner,
            AnalysisResult,
            AnalysisConfig,
            AnalysisWorkflow,
            AnalysisState,
            AnalysisRequest,
            run_analysis,
        )
        return locals()[name]

    raise AttributeError(f"module '{__name__}' has no attribute '{name}'")

__all__ = [
    # Extraction module
    "ExtractionRunner",
    "ExtractionResult",
    "ExtractionWorkflow",
    "ExtractionState",
    "ExtractionRequest",
    # Processing module
    "ProcessingRunner",
    "ProcessingResult",
    "ProcessingWorkflow",
    "TableState",
    "TableRequest",
    # Analysis module
    "AnalysisRunner",
    "AnalysisResult",
    "AnalysisConfig",
    "AnalysisWorkflow",
    "AnalysisState",
    "AnalysisRequest",
    "run_analysis",
]
