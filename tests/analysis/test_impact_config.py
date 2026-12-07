import os
import subprocess
import sys

import pytest


@pytest.mark.parametrize("value,expected", [
    ("off", "off"), (" ON ", "on"), ("Off", "off"),
])
def test_impact_note_environment_constant(value, expected):
    env = {**os.environ, "IMPACT_NOTE": value}
    result = subprocess.run(
        [sys.executable, "-c", "from emend.config import IMPACT_NOTE; print(IMPACT_NOTE)"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0 and result.stdout.strip() == expected


@pytest.mark.parametrize("name,value", [
    ("CONTEXT_MODE", "functions"),
    ("RELATED_CONTEXT", "usage,off"),
    ("IMPACT_NOTE", "maybe"),
    ("IMPACT_NOTE_TIMEOUT_S", "nan"),
    ("IMPACT_NOTE_TIMEOUT_S", "9"),
])
def test_bad_worker_config_does_not_break_api_import_but_rejects_startup(name, value):
    env = {**os.environ, "CONTEXT_MODE": "window", "RELATED_CONTEXT": "off",
           "IMPACT_NOTE": "off", "IMPACT_NOTE_TIMEOUT_S": "60", name: value}
    api = subprocess.run(
        [sys.executable, "-c", "import emend.api.app"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert api.returncode == 0, api.stderr
    worker = subprocess.run(
        [sys.executable, "-c",
         "import asyncio; from emend.worker.arq_app import on_startup; "
         "asyncio.run(on_startup({}))"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert worker.returncode != 0
    assert name in worker.stderr


def test_worker_config_reports_all_bad_values_at_once():
    env = {**os.environ, "CONTEXT_MODE": "functions", "RELATED_CONTEXT": "usage,off",
           "IMPACT_NOTE": "maybe", "IMPACT_NOTE_TIMEOUT_S": "oops"}
    worker = subprocess.run(
        [sys.executable, "-c", "from emend.config import validate_worker_config; "
         "validate_worker_config()"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert worker.returncode != 0
    assert all(name in worker.stderr for name in
               ("CONTEXT_MODE", "RELATED_CONTEXT", "IMPACT_NOTE", "IMPACT_NOTE_TIMEOUT_S"))


def test_invalid_worker_switches_keep_raw_values_and_safe_import_defaults():
    env = {**os.environ, "CONTEXT_MODE": "functions", "RELATED_CONTEXT": "usage,off",
           "IMPACT_NOTE": "maybe", "IMPACT_NOTE_TIMEOUT_S": "oops"}
    result = subprocess.run(
        [sys.executable, "-c", "from emend import config; "
         "print(config.CONTEXT_MODE, config.RELATED_CONTEXT, config.IMPACT_NOTE, "
         "config.IMPACT_NOTE_TIMEOUT_S); "
         "print(config._RAW_CONTEXT_MODE, config._RAW_RELATED_CONTEXT, "
         "config._RAW_IMPACT_NOTE, config._RAW_IMPACT_NOTE_TIMEOUT_S)"],
        env=env, capture_output=True, text=True, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["window off off 60.0", "functions usage,off maybe oops"]


@pytest.mark.parametrize("value,expected", [
    (None, "60.0"), ("10", "10.0"), ("300", "300.0"),
    (" 12.5 ", "12.5"),
])
def test_impact_timeout_environment_constant(value, expected):
    env = {**os.environ, "IMPACT_NOTE": "off"}
    if value is None:
        env.pop("IMPACT_NOTE_TIMEOUT_S", None)
    else:
        env["IMPACT_NOTE_TIMEOUT_S"] = value
    result = subprocess.run(
        [sys.executable, "-c", "from emend.config import IMPACT_NOTE_TIMEOUT_S; "
         "print(IMPACT_NOTE_TIMEOUT_S)"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode == 0 and result.stdout.strip() == expected


@pytest.mark.parametrize("value", ["", "abc", "nan", "inf", "-inf", "9.9", "300.1"])
def test_impact_timeout_invalid_value_fails_worker_validation(value):
    env = {**os.environ, "IMPACT_NOTE": "off", "IMPACT_NOTE_TIMEOUT_S": value}
    result = subprocess.run(
        [sys.executable, "-c", "from emend.config import validate_worker_config; "
         "validate_worker_config()"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "IMPACT_NOTE_TIMEOUT_S must be a number from 10 to 300" in result.stderr
