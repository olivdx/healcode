import subprocess
from pathlib import Path

import pytest

from evaluation.prepare import load_prepared, prepare_case
from evaluation.sandbox import SandboxError, SandboxRunner, _sandbox_flags
from evaluation.schema import load_case


FIXTURE = Path(__file__).resolve().parents[2] / "evaluation" / "fixtures" / "zero_division"


def test_local_bare_remote_pins_buggy_commit(tmp_path):
    case = load_case(FIXTURE)
    prepared = prepare_case(case, cache_root=tmp_path, build_image=False)
    actual = subprocess.check_output([
        "git", "--git-dir", str(prepared.bare), "rev-parse", "refs/heads/base"], text=True,
    ).strip()
    assert actual == prepared.sha
    assert load_prepared(case, tmp_path) == prepared


def test_sandbox_requires_explicit_trust_and_sets_limits():
    case = load_case(FIXTURE)
    with pytest.raises(SandboxError, match="--i-trust"):
        SandboxRunner(case, "unused", mode="local")
    flags = _sandbox_flags("example")
    assert flags[flags.index("--network") + 1] == "none"
    assert flags[flags.index("--cap-drop") + 1] == "ALL"
    assert flags[flags.index("--user") + 1] == "1000:1000"
