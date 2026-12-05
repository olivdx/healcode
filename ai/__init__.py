"""
AI Service System - A modular AI orchestration and context management system

This package provides advanced AI orchestration, multi-model adapters, and context management for code and enterprise workflows.
"""

from typing import TYPE_CHECKING

__version__ = "1.0.0"
__author__ = "AI Service Team"
__email__ = "team@aiservice.com"

if TYPE_CHECKING:
    from .services.ai_service import AIService

__all__ = [
    "AIService"
]


def __getattr__(name: str):
    if name == "AIService":
        from .services.ai_service import AIService

        return AIService
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


