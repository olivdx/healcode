import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest

from emend.analysis.deps import build_dependency_context
from emend.analysis.functions import FunctionLocator
from emend.domain.error_event import ErrorEvent, Frame
from emend.fixer.context import ContextPiece
from emend.worker import job as job_mod


class EmptyLLM:
    def __init__(self):
        self.prompts = []

    async def complete(self, prompt):
        self.prompts.append(prompt)
        return ""


class Workspace:
    def reset(self, worktree):
        return None


def make_run(root):
    llm = EmptyLLM()
    run = job_mod._JobRun.__new__(job_mod._JobRun)
    run.job_id = uuid4()
    run.workspace = Workspace()
    run.worktree = root
    run.project = SimpleNamespace(guardrail=lambda key: {
        "max_attempts": 1, "max_files": 10, "max_diff_lines": 200}[key])
    run.deps = SimpleNamespace(llm=llm, function_analyzer=FunctionLocator(), max_context_chars=60_000)
    records = []

    async def history():
        return 0, None

    async def record(*args):
        records.append(args)

    run._attempt_history = history
    run._record_attempt = record
    return run, llm, records


def _source(root):
    (root / "helper.py").write_text("def helper(x):\n    return x + 1\n")
    (root / "app.py").write_text(
        "from helper import helper\nclass Box:\n    def fail(self, x):\n"
        "        return helper(x)\n")
    return ErrorEvent(exception_type="ValueError", exception_value="bad",
                      frames=[Frame(filename="app.py", lineno=4, function="fail")])


@pytest.mark.asyncio
async def test_dependency_job_adds_context_and_count_only_log(tmp_path, monkeypatch, caplog):
    event = _source(tmp_path)
    monkeypatch.setattr(job_mod, "RELATED_CONTEXT", "deps,class")
    run, llm, records = make_run(tmp_path)
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    await run._patch_loop(event)
    assert len(records) == 1
    assert "<dependency_context>" in llm.prompts[0]
    assert "definition: helper" in llm.prompts[0]
    assert "definition: Box" in llm.prompts[0]
    stats = [r.message for r in caplog.records if r.message.startswith("context stats")]
    assert len(stats) == 1
    assert f"job={run.job_id}" in stats[0]
    assert "related_context=class,deps" in stats[0]
    assert "deps=1" in stats[0] and "class_chars=" in stats[0]
    assert "helper.py" not in stats[0] and "Box" not in stats[0]
    assert {item.split("=", 1)[0] for item in stats[0].split()[2:]} == {
        "job", "context_mode", "related_context", "frames", "function", "window",
        "related_sites", "primary_chars", "related_chars", "deps",
        "deps_chars", "class_chars",
    }


@pytest.mark.asyncio
async def test_dependency_job_off_skips_analysis_and_failure_is_isolated(tmp_path, monkeypatch):
    from emend.analysis import deps as deps_mod

    event = _source(tmp_path)
    calls = []

    def broken(*args):
        calls.append(1)
        raise RuntimeError("internal dependency failure")

    monkeypatch.setattr(deps_mod, "build_dependency_context", broken)
    monkeypatch.setattr(job_mod, "RELATED_CONTEXT", "off")
    run, llm, _ = make_run(tmp_path)
    await run._patch_loop(event)
    assert calls == []
    assert "<dependency_context>" not in llm.prompts[0]
    monkeypatch.setattr(job_mod, "RELATED_CONTEXT", "deps")
    run, llm, _ = make_run(tmp_path)
    await run._patch_loop(event)
    assert calls == [1]
    assert "<dependency_context>" not in llm.prompts[0]


@pytest.mark.asyncio
async def test_dependency_job_timeout_still_calls_llm(tmp_path, monkeypatch):
    event = _source(tmp_path)
    monkeypatch.setattr(job_mod, "RELATED_CONTEXT", "deps")

    async def timed_out(awaitable, *, timeout):
        assert timeout == 20.0
        awaitable.close()
        raise TimeoutError("dependency step timed out")

    monkeypatch.setattr(job_mod.asyncio, "wait_for", timed_out)
    run, llm, _ = make_run(tmp_path)
    await run._patch_loop(event)
    assert len(llm.prompts) == 1
    assert "<dependency_context>" not in llm.prompts[0]


def test_concurrent_dependency_calls_have_independent_results(tmp_path):
    roots = [tmp_path / "a", tmp_path / "b"]
    for root, name in zip(roots, ("first", "second")):
        root.mkdir()
        (root / "helper.py").write_text(f"def {name}():\n    return 1\n")
        (root / "app.py").write_text(f"from helper import {name}\ndef fail():\n    return {name}()\n")

    def run(root):
        piece = ContextPiece("app.py", 2, 3, "function", "fail")
        return build_dependency_context(root, [piece], {"deps"}, 10_000).text

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.map(run, roots)
    assert "definition: first" in left and "second" not in left
    assert "definition: second" in right and "first" not in right
