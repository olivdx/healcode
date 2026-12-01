import logging

import pytest

from healcode import logging as hc_logging


@pytest.fixture
def clean_healcode_logger(monkeypatch):
    logger = logging.getLogger("healcode")
    saved = (list(logger.handlers), logger.level)
    logger.handlers = []
    logger.setLevel(logging.NOTSET)
    # Pretend nothing configured the root logger (pytest installs its own handlers).
    monkeypatch.setattr(hc_logging, "_root_configured", lambda: False)
    yield logger
    logger.handlers = saved[0]
    logger.setLevel(saved[1])


def test_configure_logging_defaults_to_info(clean_healcode_logger, monkeypatch):
    monkeypatch.delenv("LOG_LEVEL", raising=False)
    hc_logging.configure_logging()
    assert clean_healcode_logger.level == logging.INFO
    assert len(clean_healcode_logger.handlers) == 1


def test_configure_logging_reads_env_and_is_idempotent(clean_healcode_logger, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "debug")
    hc_logging.configure_logging()
    hc_logging.configure_logging()
    assert clean_healcode_logger.level == logging.DEBUG
    assert len(clean_healcode_logger.handlers) == 1


def test_configure_logging_invalid_level_falls_back_to_info(clean_healcode_logger, monkeypatch):
    monkeypatch.setenv("LOG_LEVEL", "chatty")
    hc_logging.configure_logging()
    assert clean_healcode_logger.level == logging.INFO


def test_configure_logging_respects_existing_root_config(monkeypatch):
    logger = logging.getLogger("healcode")
    saved = (list(logger.handlers), logger.level)
    monkeypatch.setattr(hc_logging, "_root_configured", lambda: True)
    try:
        logger.handlers = []
        hc_logging.configure_logging("DEBUG")
        assert logger.handlers == [] and logger.level == saved[1]
    finally:
        logger.handlers = saved[0]
