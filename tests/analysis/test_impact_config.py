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


def test_impact_note_invalid_value_fails_at_import():
    env = {**os.environ, "IMPACT_NOTE": "maybe"}
    result = subprocess.run(
        [sys.executable, "-c", "import emend.worker.arq_app"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "invalid IMPACT_NOTE; valid values: off, on" in result.stderr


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
def test_impact_timeout_invalid_value_fails_at_import(value):
    env = {**os.environ, "IMPACT_NOTE": "off", "IMPACT_NOTE_TIMEOUT_S": value}
    result = subprocess.run(
        [sys.executable, "-c", "import emend.worker.arq_app"],
        env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "invalid IMPACT_NOTE_TIMEOUT_S; expected a number from 10 to 300" in result.stderr
