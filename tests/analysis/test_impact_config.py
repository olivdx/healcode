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
