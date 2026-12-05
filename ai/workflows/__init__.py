"""
AI Workflows Package

This package contains LangGraph-based workflows for advanced code analysis and error handling.
"""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .error_analysis_graph import AnalysisState, ErrorAnalysisWorkflow
    from .config import WorkflowConfig

__all__ = [
    "ErrorAnalysisWorkflow",
    "AnalysisState", 
    "WorkflowConfig"
]


def __getattr__(name: str):
    if name in {"ErrorAnalysisWorkflow", "AnalysisState"}:
        from .error_analysis_graph import AnalysisState, ErrorAnalysisWorkflow

        return {"ErrorAnalysisWorkflow": ErrorAnalysisWorkflow, "AnalysisState": AnalysisState}[name]
    if name == "WorkflowConfig":
        from .config import WorkflowConfig

        return WorkflowConfig
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
