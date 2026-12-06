"""Emend's runtime must not load the legacy AI, editor or indexer packages."""

import ast
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN = {"ai", "editor", "indexer"}


def _violations(source: str) -> list[str]:
    tree = ast.parse(source)
    bad = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            bad.extend(alias.name for alias in node.names if alias.name.split(".")[0] in FORBIDDEN)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            if node.module and node.module.split(".")[0] in FORBIDDEN:
                bad.append(node.module)
        elif isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            arg = node.args[0].value
            if not isinstance(arg, str) or arg.split(".")[0] not in FORBIDDEN:
                continue
            func = node.func
            if (
                isinstance(func, ast.Name) and func.id in {"__import__", "import_module"}
                or isinstance(func, ast.Attribute) and func.attr == "import_module"
            ):
                bad.append(arg)
    return bad


def test_emend_sources_have_no_legacy_imports():
    violations = {
        path.relative_to(ROOT).as_posix(): found
        for path in (ROOT / "emend").rglob("*.py")
        if (found := _violations(path.read_text(encoding="utf-8")))
    }
    assert violations == {}


def test_worker_import_does_not_import_legacy_ai():
    process = subprocess.run(
        [sys.executable, "-c", "import sys, emend.worker.arq_app; "
         "assert not any(k == 'ai' or k.startswith('ai.') for k in sys.modules)"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert process.returncode == 0, process.stderr
