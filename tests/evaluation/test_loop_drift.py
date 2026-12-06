import asyncio
import hashlib
import inspect
import re
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from emend.db.models import ErrorEvent as EventRow, ErrorGroup, GroupStatus, Project
from emend.db.models import GUARDRAIL_DEFAULTS
from emend.analysis.functions import FunctionLocator
from emend.domain.error_event import ErrorEvent, Frame
from emend.fixer.llm import LLMTemporarilyUnavailable
from emend.worker.job import _JobRun

from evaluation.configurations import configuration
from evaluation.fake import ScriptedLLM
from evaluation.loop import (
    PRODUCTION_PATCH_LOOP_SHA256, LoopOptions,
    run_patch_loop, select_frames,
)
from evaluation.tools.update_loop_hash import production_loop_hash


GOOD = {"root_cause": "zero denominator", "summary": "use zero", "edits": [
    {"path": "app.py", "search": "    return 1 / 0", "replace": "    return 0"}]}
BAD_SEARCH = {"root_cause": "x", "summary": "x", "edits": [
    {"path": "app.py", "search": "missing", "replace": "x"}]}
SYNTAX = {"root_cause": "x", "summary": "x", "edits": [
    {"path": "app.py", "search": "    return 1 / 0", "replace": "    return ("}]}
DENIED = {"root_cause": "x", "summary": "x", "edits": [
    {"path": ".env", "search": "", "replace": "SECRET=hidden"}]}
EVENT = ErrorEvent(exception_type="ZeroDivisionError", exception_value="division by zero",
                   frames=[Frame(filename="app.py", lineno=2, function="value")])


class RecordingWorkspace:
    def __init__(self, root: Path):
        self.root = root
        self.resets = 0
        self.diffs = 0

    def diff(self, worktree):
        self.diffs += 1
        return "diff --git a/app.py b/app.py\n+fixed\n"

    def reset(self, worktree):
        self.resets += 1
        (self.root / "app.py").write_text("def value():\n    return 1 / 0\n")

    def grep(self, worktree, identifier, max_lines=200):
        return [("caller.py", 1, "print(value())")] if identifier == "value" else []


def _worktree(path: Path):
    path.mkdir()
    (path / "app.py").write_text("def value():\n    return 1 / 0\n")
    (path / "caller.py").write_text("print(value())\n")
    return RecordingWorkspace(path)


async def _production(path: Path, responses, *, event=EVENT, source=None, function=False):
    ws = _worktree(path)
    if source is not None:
        (path / "app.py").write_text(source)
        (path / "helper.py").write_text("def helper(x):\n    return x + 1\n")
    llm = ScriptedLLM(responses)
    run = _JobRun.__new__(_JobRun)
    run.job_id = uuid4()
    run.workspace = ws
    run.worktree = path
    run.project = SimpleNamespace(guardrail=lambda key: {
        "max_attempts": 3, "max_files": 10, "max_diff_lines": 200}[key])
    run.deps = SimpleNamespace(llm=llm, function_analyzer=FunctionLocator() if function else None,
                               max_context_chars=60_000)
    records = []

    async def history():
        return len(records), records[-1][3] if records else None

    async def record(n, proposal, diff, error):
        records.append((n, proposal, diff, error))

    run._attempt_history = history
    run._record_attempt = record
    for _ in range(5):
        try:
            await run._patch_loop(event)
            break
        except LLMTemporarilyUnavailable:
            continue
    return llm.prompts, ws.resets, len(records)


async def _mirror(path: Path, responses, *, event=EVENT, source=None, config_name="window"):
    ws = _worktree(path)
    if source is not None:
        (path / "app.py").write_text(source)
        (path / "helper.py").write_text("def helper(x):\n    return x + 1\n")
    llm = ScriptedLLM(responses)

    async def no_wait(_seconds):
        return None

    result = await run_patch_loop(ws, path, event, llm, configuration(config_name),
                                  LoopOptions(), sleep=no_wait)
    return llm.prompts, ws.resets, result.attempts_recorded


@pytest.mark.asyncio
@pytest.mark.parametrize("responses", [
    [{"proposal": GOOD}],
    [{"text": "not json"}, {"proposal": GOOD}],
    [{"proposal": BAD_SEARCH}, {"proposal": GOOD}],
    [{"proposal": SYNTAX}, {"proposal": GOOD}],
    [{"text": ""}, {"proposal": GOOD}],
    [{"proposal": DENIED}] * 3,
    [{"error": "timeout", "retry_after_s": 0}, {"proposal": GOOD}],
], ids=["success", "invalid-json", "patch-error", "syntax-error", "empty",
        "guardrail", "timeout-deferral"])
async def test_prompt_reset_and_attempt_drift(tmp_path, responses):
    production = await _production(tmp_path / "production", responses)
    mirror = await _mirror(tmp_path / "mirror", responses)
    assert mirror == production


@pytest.mark.asyncio
@pytest.mark.parametrize("switch,config_name", [
    ("deps,class", "function+deps+class"),
    ("usage,deps,class", "function+usage+deps+class"),
])
async def test_dependency_layers_match_production_prompt_sequence(
    tmp_path, monkeypatch, switch, config_name
):
    from emend.worker import job as job_module

    monkeypatch.setattr(job_module, "RELATED_CONTEXT", switch)
    source = ("from helper import helper\nclass Box:\n"
              "    def value(self):\n        return helper(1 / 0)\n")
    event = ErrorEvent(exception_type="ZeroDivisionError", exception_value="division by zero",
                       frames=[Frame(filename="app.py", lineno=4, function="value")])
    responses = [{"text": "not json"}] * 3
    production = await _production(tmp_path / "production", responses, event=event,
                                   source=source, function=True)
    mirror = await _mirror(tmp_path / "mirror", responses, event=event,
                           source=source, config_name=config_name)
    assert mirror == production
    assert len(production[0]) == 3
    assert "<dependency_context>" in production[0][0]
    assert "definition: helper" in production[0][0]
    assert "definition: Box" in production[0][0]


@pytest.mark.asyncio
async def test_frame_selection_matches_production_analyze_with_sqlite(session_factory, tmp_path):
    (tmp_path / "app.py").write_text("def value():\n    return 1 / 0\n")
    mappings = [{"from": "/srv/app/", "to": ""}]
    project = Project(name="demo", github_installation_id=1, repo_full_name="x/y",
                      base_branch="base", path_mappings=mappings, guardrails={},
                      ingest_key_hash="x")
    async with session_factory() as session:
        session.add(project)
        await session.flush()
        group = ErrorGroup(project_id=project.id, source="generic", external_id="f" * 32,
                           title="error", status=GroupStatus.fixing, event_count=1)
        session.add(group)
        await session.flush()
        await session.commit()
    run = _JobRun.__new__(_JobRun)
    run.worktree = tmp_path
    run.project = project
    run.group = group
    run.deps = SimpleNamespace(session_factory=session_factory)
    for frames in (
        [Frame(filename="/srv/app/app.py", lineno=2),
         Frame(filename="/srv/app/missing.py", lineno=2),
         Frame(filename="/srv/app/app.py", lineno=1, in_app=False)],
        [Frame(filename="/srv/app/missing.py", lineno=2)],
    ):
        event = ErrorEvent(exception_type="ZeroDivisionError", frames=frames)
        async with session_factory() as session:
            session.add(EventRow(group_id=group.id, normalized=event.model_dump(mode="json")))
            await session.commit()
        actual = await run._analyze()
        expected = select_frames(event, tmp_path, mappings)
        assert actual == expected


@pytest.mark.asyncio
async def test_spy_uses_production_building_blocks(tmp_path, monkeypatch):
    import evaluation.loop as module

    called = []
    for name in ("build_context_ex", "find_call_sites", "build_prompt",
                 "llm_complete_with_info", "parse_proposal", "apply_edits", "check_syntax"):
        original = getattr(module, name)

        def wrapper(*args, _original=original, _name=name, **kwargs):
            called.append(_name)
            return _original(*args, **kwargs)

        monkeypatch.setattr(module, name, wrapper)
    ws = _worktree(tmp_path / "spy")
    result = await run_patch_loop(ws, ws.root, EVENT, ScriptedLLM([{"proposal": GOOD}]),
                                  configuration("function+usage"), LoopOptions())
    assert result.outcome == "patched"
    assert set(called) == {"build_context_ex", "find_call_sites", "build_prompt",
                           "llm_complete_with_info", "parse_proposal", "apply_edits", "check_syntax"}


def test_production_patch_loop_tripwire():
    assert LoopOptions().max_attempts == GUARDRAIL_DEFAULTS["max_attempts"]
    assert LoopOptions().max_files == GUARDRAIL_DEFAULTS["max_files"]
    assert LoopOptions().max_diff_lines == GUARDRAIL_DEFAULTS["max_diff_lines"]
    via_inspect = hashlib.sha256(re.sub(
        r"\s+", " ", inspect.getsource(_JobRun._patch_loop)).strip().encode()).hexdigest()
    assert production_loop_hash() == via_inspect
    assert via_inspect == PRODUCTION_PATCH_LOOP_SHA256, (
        "production patch loop changed: re-check evaluation/loop.py, then update the hash with "
        "`python -m evaluation.tools.update_loop_hash`"
    )


def test_tripwire_update_tool_writes_reviewed_hash_to_copy(tmp_path):
    from evaluation.tools.update_loop_hash import update_hash_file

    source = Path(__file__).resolve().parents[2] / "evaluation" / "loop.py"
    copy = tmp_path / "loop.py"
    copy.write_text(source.read_text().replace(PRODUCTION_PATCH_LOOP_SHA256, "0" * 64))
    assert production_loop_hash() in update_hash_file(copy)
    assert PRODUCTION_PATCH_LOOP_SHA256 in copy.read_text()


@pytest.mark.asyncio
async def test_unexpected_script_exhaustion_keeps_call_count_without_provider_text(tmp_path):
    ws = _worktree(tmp_path / "exhausted")
    llm = ScriptedLLM([{"text": "not json"}])
    result = await run_patch_loop(ws, ws.root, EVENT, llm, configuration("window"),
                                  LoopOptions())
    assert result.outcome == "harness_error"
    assert result.llm_calls == 2 and result.attempts_recorded == 1
    assert result.attempt_info[-1]["error_class"] == "RuntimeError"
    assert "prompt" not in str(result.attempt_info)


@pytest.mark.asyncio
async def test_existing_frame_with_empty_context_still_calls_llm(tmp_path):
    ws = _worktree(tmp_path / "empty")
    (ws.root / "app.py").write_text("")
    llm = ScriptedLLM([{"text": "not json"}])
    result = await run_patch_loop(ws, ws.root, EVENT, llm, configuration("window"),
                                  LoopOptions(max_attempts=1))
    assert result.context_stats["context_empty"] is True
    assert result.outcome == "invalid_proposal" and result.llm_calls == 1
    assert len(llm.prompts) == 1
