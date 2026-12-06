"""Static source analysis for Emend jobs."""

from .functions import FunctionLocator, FunctionSpan, build_default_locator

__all__ = ["FunctionLocator", "FunctionSpan", "build_default_locator"]
