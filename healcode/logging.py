"""Logging setup for ``healcode.*`` loggers (API and worker processes).

Only the ``healcode`` logger is configured; it is left alone when the process has
already configured logging (root handlers present, e.g. a test harness or a custom
``--log-config``) or when it was configured before.
"""

import logging
import os

_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"


def _resolve_level(level: str | None) -> int:
    name = (level or os.environ.get("LOG_LEVEL") or "INFO").strip().upper()
    value = logging.getLevelName(name)
    return value if isinstance(value, int) else logging.INFO


def _root_configured() -> bool:
    return bool(logging.getLogger().handlers)


def configure_logging(level: str | None = None) -> None:
    """Send ``healcode.*`` records at ``level`` (default: env ``LOG_LEVEL`` or INFO) to stderr."""
    logger = logging.getLogger("healcode")
    if logger.handlers or _root_configured():
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter(_FORMAT))
    logger.addHandler(handler)
    logger.setLevel(_resolve_level(level))
