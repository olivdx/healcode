import json

import pytest

from evaluation.configurations import CONFIGURATIONS, configuration
from evaluation.schema import CaseError, load_case


def test_registry_has_explicit_per_run_options():
    assert set(CONFIGURATIONS) == {
        "window", "function", "function+usage", "function+deps",
        "function+deps+class", "function+usage+deps+class",
    }
    assert not configuration("window").use_function_locator
    assert configuration("function").use_function_locator
    assert configuration("function+usage").use_related_usage
    assert configuration("function+deps").active_layers == {"deps"}
    assert configuration("function+deps+class").active_layers == {"deps", "class"}
    assert configuration("function+usage+deps+class").active_layers == {"usage", "deps", "class"}


def test_url_case_requires_pinned_commit(tmp_path):
    manifest = {
        "id": "example", "language": "python", "source": "manual",
        "contamination_risk": "low", "tags": [], "repo": "https://example.invalid/repo.git",
        "image": "python:3.11-slim", "target_tests": ["tests/test_bug.py::test_bug"],
        "test_cmd": ["python", "-m", "pytest", "{target}"],
        "regression_cmd": ["python", "-m", "pytest", "tests/test_other.py"],
        "path_mappings": [{"from": "/case/", "to": ""}],
    }
    (tmp_path / "case.json").write_text(json.dumps(manifest))
    with pytest.raises(CaseError, match="pinned commit"):
        load_case(tmp_path)
    manifest["commit"] = "a" * 40
    (tmp_path / "case.json").write_text(json.dumps(manifest))
    assert load_case(tmp_path).commit == "a" * 40
