"""B1 case capture, pinning and sandbox guard tests."""

import ast
import json
import os
import subprocess
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path

import pytest

from evaluation.build_case import capture_failure
from evaluation.configurations import CONFIGURATIONS, configuration
from evaluation.prepare import load_prepared, prepare_case
from evaluation.sandbox import SandboxError, SandboxRunner, TestOutput as SandboxOutput, _sandbox_flags
from evaluation.schema import CaseError, load_case


FIXTURE = Path(__file__).resolve().parents[2] / "evaluation" / "fixtures" / "zero_division"


def _output(trace: str, *, message: str = "ZeroDivisionError: division by zero") -> SandboxOutput:
    suite = ET.Element("testsuite")
    testcase = ET.SubElement(suite, "testcase", classname="tests.test_mathops", name="test_failure")
    ET.SubElement(testcase, "failure", message=message).text = trace
    return SandboxOutput(1, "", "", False, ET.tostring(suite, encoding="unicode"))


def test_configuration_registry_is_explicit_data():
    assert set(CONFIGURATIONS) == {
        "window", "function", "function+usage", "function+deps",
        "function+deps+class", "function+usage+deps+class",
    }
    assert not configuration("window").use_function_locator
    assert configuration("function+usage").use_related_usage
    with pytest.raises(ValueError):
        configuration("missing")


def test_emend_never_imports_evaluation():
    emend = Path(__file__).resolve().parents[2] / "emend"
    for source in emend.rglob("*.py"):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert not any(alias.name == "evaluation" or alias.name.startswith("evaluation.")
                               for alias in node.names), source
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module != "evaluation" and not node.module.startswith("evaluation."), source


def test_schema_requires_pin_for_url_and_validates_artifacts(tmp_path):
    raw = json.loads((FIXTURE / "case.json").read_text())
    raw["repo"] = "https://example.invalid/repo.git"
    (tmp_path / "case.json").write_text(json.dumps(raw))
    with pytest.raises(CaseError, match="pinned commit"):
        load_case(tmp_path)
    case = load_case(FIXTURE, ready=True)
    assert case.id == "zero_division"


def test_capture_preserves_order_and_rejects_unmapped_frames(tmp_path):
    (tmp_path / "mathops.py").write_text("raise ZeroDivisionError\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_mathops.py").write_text("pass\n")
    case = load_case(FIXTURE)
    trace = (
        '  File "/case/tests/test_mathops.py", line 1, in test_failure\n'
        '  File "/outside/evil.py", line 1, in evil\n'
        '  File "/usr/local/lib/python3.11/site-packages/pkg/core.py", line 1, in wrapper\n'
        '  File "/case/mathops.py", line 1, in average\n'
        'ZeroDivisionError: division by zero\n'
    )
    event = capture_failure(_output(trace), tmp_path, case).event
    assert [(f.filename, f.in_app) for f in event.frames] == [
        ("tests/test_mathops.py", False),
        ("/usr/local/lib/python3.11/site-packages/pkg/core.py", False),
        ("mathops.py", True)]
    with pytest.raises(CaseError, match="no non-test"):
        capture_failure(_output(trace.replace("/case/mathops.py", "/outside/mathops.py")), tmp_path, case)


def test_capture_rejects_assertion_and_allows_override(tmp_path):
    (tmp_path / "mathops.py").write_text("assert False\n")
    trace = '  File "/case/mathops.py", line 1, in bad\nAssertionError\n'
    output = _output(trace, message="AssertionError")
    case = load_case(FIXTURE)
    with pytest.raises(CaseError, match="AssertionError-only"):
        capture_failure(output, tmp_path, case)
    assert capture_failure(output, tmp_path, case, allow_assertion=True).event.exception_type == "AssertionError"


def test_prepare_pins_base_and_cannot_reuse_mismatched_manifest(tmp_path):
    case = load_case(FIXTURE)
    prepared = prepare_case(case, cache_root=tmp_path, build_image=False)
    actual = subprocess.check_output([
        "git", "--git-dir", str(prepared.bare), "rev-parse", "refs/heads/base"], text=True,
    ).strip()
    assert actual == prepared.sha
    assert load_prepared(case, tmp_path) == prepared
    with pytest.raises(CaseError, match="does not match"):
        load_prepared(replace(case, commit="0" * 40), tmp_path)


def test_docker_flags_and_local_mode_guard():
    flags = _sandbox_flags("test")
    for flag in ("--rm", "--network", "none", "--cap-drop", "ALL", "--security-opt",
                 "no-new-privileges", "--pids-limit", "256", "--memory", "2g",
                 "--cpus", "2", "--user", "1000:1000", "--tmpfs", "/tmp"):
        assert flag in flags
    case = load_case(FIXTURE)
    with pytest.raises(SandboxError, match="--i-trust"):
        SandboxRunner(case, "unused", mode="local")
    with pytest.raises(SandboxError, match="bundled"):
        SandboxRunner(replace(case, directory=Path("/tmp/not-bundled")), "unused",
                      mode="local", trusted=True)


def test_local_sandbox_rejects_non_posix_before_launch(monkeypatch):
    from evaluation import sandbox

    monkeypatch.setattr(sandbox, "_LOCAL_POSIX", False)
    case = load_case(FIXTURE)
    with pytest.raises(SandboxError, match="local sandbox requires POSIX; use the docker sandbox"):
        SandboxRunner(case, "unused", mode="local", trusted=True)


@pytest.mark.skipif(os.name != "posix", reason="local sandbox requires POSIX")
def test_real_local_build_case_captures_deterministic_source_failure(tmp_path):
    from evaluation.build_case import build_case

    case = load_case(FIXTURE)
    prepared = prepare_case(case, cache_root=tmp_path, build_image=False)
    with pytest.warns(RuntimeWarning, match="LOCAL SANDBOX DISABLED"):
        event = build_case(case, prepared, sandbox="local", trusted=True)
    assert event.exception_type == "ZeroDivisionError"
    assert event.frames[-1].filename == "mathops.py"
    assert event.frames[-1].in_app
    assert load_case(FIXTURE, ready=True)


@pytest.mark.skipif(os.name != "posix", reason="local sandbox requires POSIX")
def test_build_case_rejects_nondeterministic_failure(tmp_path, monkeypatch):
    from evaluation.build_case import build_case

    case = load_case(FIXTURE)
    prepared = prepare_case(case, cache_root=tmp_path, build_image=False)
    calls = iter((2, 1))

    def fake_run(self, source, command, *, target=None, timeout_s=120, junit=True):
        line = next(calls)
        return _output(f'  File "/case/mathops.py", line {line}, in average\n'
                       'ZeroDivisionError: division by zero\n')

    monkeypatch.setattr(SandboxRunner, "run", fake_run)
    with pytest.warns(RuntimeWarning):
        with pytest.raises(CaseError, match="nondeterministic"):
            build_case(case, prepared, sandbox="local", trusted=True)


@pytest.mark.skipif(os.name != "posix", reason="local sandbox requires POSIX")
def test_local_sandbox_has_hard_timeout(tmp_path):
    case = load_case(FIXTURE)
    with pytest.warns(RuntimeWarning):
        runner = SandboxRunner(case, "unused", mode="local", trusted=True)
    output = runner.run(tmp_path, ("python", "-c", "import time; time.sleep(5)"),
                        timeout_s=0.1, junit=False)
    assert output.timed_out
