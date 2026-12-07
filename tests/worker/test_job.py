import asyncio
import json
import logging
import re
import subprocess
import uuid
from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from emend.db.models import (
    ErrorEvent as ErrorEventRow,
    ErrorGroup,
    FixJob,
    GroupStatus,
    JobAttempt,
    JobState,
    Project,
    ProjectMode,
)
from emend.domain.error_event import ErrorEvent, Frame
from emend.fixer.llm import (
    LLMEmptyResponse, LLMResult, LLMTemporarilyUnavailable, ProposalError,
)
from emend.worker.job import (
    Deferred,
    InMemoryLocker,
    RedisLocker,
    WorkerDeps,
    llm_defer_delay,
    run_fix_job,
)

GOOD_FIX = json.dumps(
    {
        "root_cause": "division by zero in total()",
        "summary": "divide by the number of items instead of zero",
        "edits": [
            {
                "path": "app.py",
                "search": "    return sum(xs) / 0",
                "replace": "    return sum(xs) / max(len(xs), 1)",
            }
        ],
    }
)
BAD_SEARCH = json.dumps(
    {
        "root_cause": "x",
        "summary": "y",
        "edits": [{"path": "app.py", "search": "does not exist", "replace": "z"}],
    }
)
SYNTAX_ERROR = json.dumps(
    {
        "root_cause": "x",
        "summary": "y",
        "edits": [
            {
                "path": "app.py",
                "search": "    return sum(xs) / 0",
                "replace": "    return sum(xs) / (",
            }
        ],
    }
)
GARBAGE = "I am sorry, I cannot help with that."
AUTH_SECRET = "ZmFrZQ=="
IMPACT_JSON = json.dumps({
    "summary": "Empty input now returns zero",
    "risk": "medium",
    "behavior_changes": ["Avoids division by zero"],
    "review_hints": ["Check empty list callers"],
})


def _remote_branches(bare) -> list[str]:
    out = subprocess.run(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
        cwd=bare, check=True, capture_output=True, text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def _remote_file(bare, branch: str, path: str) -> str:
    return subprocess.run(
        ["git", "show", f"{branch}:{path}"],
        cwd=bare, check=True, capture_output=True, text=True,
    ).stdout


async def _seed(
    session_factory,
    *,
    mode=ProjectMode.pr,
    base_branch="main",
    frames=None,
    job_state=JobState.QUEUED,
    group=None,
):
    if frames is None:
        frames = [
            Frame(filename="/usr/lib/python3/site.py", lineno=10, function="run", in_app=False),
            Frame(filename="/srv/app/app.py", lineno=2, function="total"),
        ]
    async with session_factory() as s:
        if group is None:
            project = Project(
                name="demo",
                github_installation_id=42,
                repo_full_name="acme/demo",
                base_branch=base_branch,
                mode=mode,
                path_mappings=[{"from": "/srv/app/", "to": ""}],
                guardrails={},
                ingest_key_hash="x",
            )
            s.add(project)
            await s.flush()
            group = ErrorGroup(
                project_id=project.id,
                source="generic",
                external_id="f" * 32,
                title="ZeroDivisionError: division by zero",
                status=GroupStatus.fixing,
                event_count=1,
            )
            s.add(group)
            await s.flush()
            event = ErrorEvent(
                exception_type="ZeroDivisionError",
                exception_value="division by zero",
                frames=frames,
            )
            s.add(ErrorEventRow(group_id=group.id, normalized=event.model_dump(mode="json")))
        job = FixJob(group_id=group.id, project_id=group.project_id, state=job_state)
        s.add(job)
        await s.commit()
        return job.id, group


@pytest.fixture
def make_deps(session_factory, remote_repo, tmp_path, fake_git_provider_cls, fake_llm_cls):
    def _make(responses, fail_open_pr=False, locker=None, function_analyzer=None):
        return WorkerDeps(
            session_factory=session_factory,
            provider=fake_git_provider_cls(clone_url=remote_repo, fail_open_pr=fail_open_pr),
            llm=fake_llm_cls(responses),
            locker=locker or InMemoryLocker(),
            workspace_root=tmp_path / "ws",
            function_analyzer=function_analyzer,
        )

    return _make


async def _load(session_factory, job_id):
    async with session_factory() as s:
        job = await s.get(FixJob, job_id)
        group = await s.get(ErrorGroup, job.group_id)
        attempts = (
            await s.execute(
                select(JobAttempt).where(JobAttempt.job_id == job_id).order_by(JobAttempt.n)
            )
        ).scalars().all()
        return job, group, list(attempts)


def _worktree(deps, job_id):
    return deps.workspace_root / "worktrees" / job_id.hex


async def test_happy_path_opens_draft_pr(session_factory, make_deps, remote_repo_path):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX])

    state = await run_fix_job(job_id, deps)

    assert state == JobState.PR_OPENED
    job, group, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.PR_OPENED
    assert job.finished_at is not None
    assert job.attempts == 1
    assert job.base_sha
    expected_branch = f"emend/err-{('f' * 32)[:16]}-{job_id.hex[:8]}"
    assert job.branch == expected_branch
    assert expected_branch in _remote_branches(remote_repo_path)
    assert "max(len(xs), 1)" in _remote_file(remote_repo_path, expected_branch, "app.py")
    assert group.status == GroupStatus.pr_open
    pr = deps.provider.prs[0]
    assert pr["labels"] == ["emend:unverified"]
    assert pr["head"] == expected_branch and pr["base"] == "main"
    assert pr["title"] == "Emend: ZeroDivisionError: division by zero"
    assert pr["installation_id"] == 42 and pr["repo_full_name"] == "acme/demo"
    for needle in (
        "division by zero in total()",
        "divide by the number of items",
        "⚠️ Not verified by running code.",
        str(job_id),
    ):
        assert needle in pr["body"]
    assert job.pr_url == "https://github.com/acme/demo/pull/1"
    assert len(attempts) == 1 and attempts[0].n == 1 and attempts[0].error is None
    assert attempts[0].proposal["root_cause"] == "division by zero in total()"
    assert "max(len(xs), 1)" in attempts[0].patch_diff
    # prompt received the mapped (repo-relative) path and code context
    assert "app.py:2 in total" in deps.llm.prompts[0]
    assert "/srv/app/" not in deps.llm.prompts[0]
    assert "return sum(xs) / 0" in deps.llm.prompts[0]
    assert not _worktree(deps, job_id).exists()
    # base branch untouched
    assert "max(len(xs)" not in _remote_file(remote_repo_path, "main", "app.py")


async def test_hostile_title_cannot_inject_real_git_commit_trailers(
    session_factory, make_deps, remote_repo_path
):
    job_id, group = await _seed(session_factory)
    hostile = (
        "x\n\nCo-authored-by: A <a@b.c>\nSigned-off-by: B <b@c.d> "
        "@org/admins #123 \u202e\u200b"
    )
    async with session_factory() as session:
        await session.execute(
            update(ErrorGroup).where(ErrorGroup.id == group.id).values(title=hostile)
        )
        await session.commit()

    deps = make_deps([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    pr = deps.provider.prs[0]
    assert pr["title"].startswith("Emend: x Co-authored-by:")
    assert "\n" not in pr["title"] and "@org" not in pr["title"]
    assert "#123" not in pr["title"] and "\u202e" not in pr["title"]
    assert "\n" not in pr["body"].splitlines()[0]

    message = subprocess.run(
        ["git", "log", "-1", "--format=%B", pr["head"]],
        cwd=remote_repo_path, check=True, capture_output=True, text=True,
    ).stdout
    assert message.strip().splitlines() == [message.strip()]
    assert message.startswith("fix: x Co-authored-by:")
    assert not any(line.startswith(("Co-authored-by:", "Signed-off-by:"))
                   for line in message.splitlines())
    assert "\u202e" not in message and "\u200b" not in message


async def test_plain_pr_title_preserves_angle_bracket_error_text(
    session_factory, make_deps
):
    job_id, group = await _seed(session_factory)
    title = "KeyError raised in <lambda> called from <module>"
    async with session_factory() as session:
        await session.execute(update(ErrorGroup).where(ErrorGroup.id == group.id).values(title=title))
        await session.commit()
    deps = make_deps([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    assert deps.provider.prs[0]["title"] == f"Emend: {title}"


async def test_impact_off_keeps_exact_pr_body_and_one_llm_call(
    session_factory, make_deps, monkeypatch, caplog
):
    from emend.fixer.llm import FixProposal
    from emend.worker import job as job_mod

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "off")
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    expected = job_mod._render_body(
        job_id, FixProposal.model_validate_json(GOOD_FIX), 1,
        "ZeroDivisionError: division by zero",
    )
    assert deps.provider.prs[0]["body"] == expected
    assert len(deps.llm.prompts) == 1
    impact_logs = [record.message for record in caplog.records
                   if record.message.startswith("impact job=")]
    assert len(impact_logs) == 1 and "status=skipped reason=off" in impact_logs[0]


async def test_impact_uses_final_successful_diff_after_failed_attempt(
    session_factory, make_deps, fake_llm_cls, monkeypatch, caplog
):
    from emend.fixer.llm import LLMResult
    from emend.worker import job as job_mod

    class InfoLLM(fake_llm_cls):
        async def complete_with_info(self, prompt):
            text = await super().complete(prompt)
            return LLMResult(text=text, input_tokens=11, output_tokens=7, latency_ms=2)

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    job_id, _ = await _seed(session_factory)
    deps = make_deps([SYNTAX_ERROR, GOOD_FIX, IMPACT_JSON])
    deps.llm = InfoLLM([SYNTAX_ERROR, GOOD_FIX, IMPACT_JSON])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 2 and len(attempts) == 2
    assert attempts[0].error and attempts[0].patch_diff
    assert attempts[1].error is None and attempts[1].patch_diff
    assert "sum(xs) / (" in attempts[0].patch_diff
    assert "max(len(xs), 1)" in attempts[1].patch_diff
    assert len(deps.llm.prompts) == 3
    assert "max(len(xs), 1)" in deps.llm.prompts[2]
    assert "sum(xs) / (" not in deps.llm.prompts[2]
    body = deps.provider.prs[0]["body"]
    assert body.startswith(job_mod._render_body(
        job_id, job_mod.FixProposal.model_validate_json(GOOD_FIX), 2,
        "ZeroDivisionError: division by zero"))
    assert "### Impact and risk (model-generated)" in body
    assert "Risk: Medium" in body
    assert body.endswith("Generated by the model from the diff; not verified.")
    impact_logs = [record.message for record in caplog.records
                   if record.message.startswith("impact job=")]
    assert len(impact_logs) == 1
    assert "status=ok reason=ok in=11 out=7 ms=" in impact_logs[0]
    assert {part.split("=", 1)[0] for part in impact_logs[0].split()[1:]} == {
        "job", "status", "reason", "in", "out", "ms"}
    assert "app.py" not in impact_logs[0] and "Empty input" not in impact_logs[0]


@pytest.mark.parametrize("response,reason", [
    ("not json", "invalid_output"),
    (json.dumps({"summary": 42, "risk": "low", "behavior_changes": [], "review_hints": []}),
     "invalid_output"),
    (json.dumps({"summary": "x" * 401, "risk": "low", "behavior_changes": [],
                 "review_hints": []}), "invalid_output"),
    (json.dumps({"summary": "x", "risk": "critical", "behavior_changes": [],
                 "review_hints": []}), "invalid_output"),
    ("", "invalid_output"),
    ("x" * 10_001, "invalid_output"),
    (LLMTemporarilyUnavailable(None, "rate limited", "rate limited"), "llm_error"),
    (LLMEmptyResponse(LLMResult(text="")), "llm_error"),
    (ProposalError("invalid completion"), "llm_error"),
])
async def test_impact_failures_do_not_defer_or_change_pr(
    session_factory, make_deps, monkeypatch, caplog, response, reason
):
    from emend.worker import job as job_mod

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX, response])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 1 and len(attempts) == 1
    assert len(deps.llm.prompts) == 2
    assert "### Impact and risk" not in deps.provider.prs[0]["body"]
    impact_logs = [record.message for record in caplog.records
                   if record.message.startswith("impact job=")]
    assert len(impact_logs) == 1 and f"status=skipped reason={reason}" in impact_logs[0]


async def test_impact_sanitizer_failure_and_missing_diff_are_isolated(
    session_factory, make_deps, monkeypatch, caplog
):
    from emend.analysis import impact
    from emend.worker import job as job_mod

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    caplog.set_level(logging.INFO, logger="emend.worker.job")

    def broken(_note):
        raise RuntimeError("hostile model text")

    monkeypatch.setattr(impact, "render_impact_note", broken)
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX, IMPACT_JSON])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    assert "### Impact and risk" not in deps.provider.prs[0]["body"]
    assert any("reason=sanitize_error" in record.message for record in caplog.records
               if record.message.startswith("impact job="))

    async def no_diff(self, attempt):
        return None

    monkeypatch.setattr(job_mod._JobRun, "_successful_patch_diff", no_diff)
    second_id, _ = await _seed(session_factory)
    second = make_deps([GOOD_FIX])
    assert await run_fix_job(second_id, second) == JobState.PR_OPENED
    assert len(second.llm.prompts) == 1
    assert "### Impact and risk" not in second.provider.prs[0]["body"]
    assert any("reason=no_diff" in record.message for record in caplog.records
               if record.message.startswith("impact job=") and str(second_id) in record.message)


async def test_impact_timeout_still_opens_normal_pr(session_factory, make_deps, monkeypatch, caplog):
    from emend.worker import job as job_mod

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    original_wait_for = job_mod.asyncio.wait_for

    async def expire(awaitable, timeout):
        if timeout == job_mod.IMPACT_NOTE_TIMEOUT_S:
            awaitable.close()
            raise TimeoutError("impact timeout")
        return await original_wait_for(awaitable, timeout)

    monkeypatch.setattr(job_mod.asyncio, "wait_for", expire)
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    assert len(deps.llm.prompts) == 1
    assert "### Impact and risk" not in deps.provider.prs[0]["body"]
    assert any("status=skipped reason=timeout" in record.message for record in caplog.records
               if record.message.startswith("impact job="))


async def test_impact_slow_llm_is_cancelled_without_leaking_task(
    session_factory, make_deps, monkeypatch, caplog
):
    from emend.worker import job as job_mod

    class SlowImpactLLM:
        def __init__(self):
            self.prompts = []
            self.pending_task = None
            self.cancelled = False

        async def complete(self, prompt):
            self.prompts.append(prompt)
            if len(self.prompts) == 1:
                return GOOD_FIX
            self.pending_task = asyncio.current_task()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled = True
                raise

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    monkeypatch.setattr(job_mod, "IMPACT_NOTE_TIMEOUT_S", 0.01)
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    job_id, _ = await _seed(session_factory)
    deps = make_deps([])
    deps.llm = SlowImpactLLM()
    tasks_before = asyncio.all_tasks()

    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 1 and len(attempts) == 1
    assert len(deps.llm.prompts) == 2
    assert deps.llm.cancelled is True
    # Python 3.12 wait_for can cancel the current task rather than allocate a child.
    assert deps.llm.pending_task is asyncio.current_task() or deps.llm.pending_task.done()
    assert asyncio.all_tasks() - tasks_before == set()
    assert "### Impact and risk" not in deps.provider.prs[0]["body"]
    assert any("status=skipped reason=timeout" in record.message for record in caplog.records
               if record.message.startswith("impact job="))


async def test_impact_on_branch_only_does_not_call_llm_again(
    session_factory, make_deps, monkeypatch
):
    from emend.worker import job as job_mod

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    job_id, _ = await _seed(session_factory, mode=ProjectMode.branch_only)
    deps = make_deps([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.BRANCH_PUSHED
    assert len(deps.llm.prompts) == 1 and deps.provider.prs == []


async def test_impact_cancellation_propagates_without_opening_pr(
    session_factory, make_deps, monkeypatch, remote_repo_path, caplog
):
    from emend.worker import job as job_mod

    monkeypatch.setattr(job_mod, "IMPACT_NOTE", "on")
    caplog.set_level(logging.INFO, logger="emend.worker.job")
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX, asyncio.CancelledError()])
    with pytest.raises(asyncio.CancelledError):
        await run_fix_job(job_id, deps)
    job, _, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.FAILED
    assert job.attempts == 1 and len(attempts) == 1
    assert job.branch and job.branch in _remote_branches(remote_repo_path)
    assert deps.provider.prs == []
    assert not any(record.message.startswith("impact job=") for record in caplog.records)


async def test_function_analyzer_context_is_sent_to_llm(
    session_factory, make_deps, monkeypatch
):
    from emend.worker import job as job_mod

    async def direct_to_thread(function, *args):
        return function(*args)

    monkeypatch.setattr(job_mod.asyncio, "to_thread", direct_to_thread)

    class FakeAnalyzer:
        def __init__(self):
            self.calls = []

        def analyze_function_at_line(self, content, path, line):
            self.calls.append((content, path, line))
            return SimpleNamespace(start_line=1, end_line=2)

    analyzer = FakeAnalyzer()
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX], function_analyzer=analyzer)

    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    prompt = deps.llm.prompts[0]
    assert "### app.py (lines 1-2)" in prompt
    assert "return sum(xs) / 0" in prompt
    assert analyzer.calls[0][1:] == ("app.py", 2)


async def test_related_context_is_added_once_and_stats_are_safe(
    session_factory, make_deps, monkeypatch, caplog
):
    from emend.fixer.related import CallSite
    from emend.fixer import related as related_mod
    from emend.worker import job as job_mod

    async def direct_to_thread(function, *args):
        return function(*args)

    monkeypatch.setattr(job_mod.asyncio, "to_thread", direct_to_thread)
    monkeypatch.setattr(job_mod, "RELATED_CONTEXT", "usage")
    calls = []

    def fake_find(*args, **kwargs):
        calls.append((args, kwargs))
        return [CallSite("caller.py", 4, 1, 5, ("value = total(xs)",), "total")]

    monkeypatch.setattr(related_mod, "find_call_sites", fake_find)

    class FakeAnalyzer:
        def analyze_function_at_line(self, content, path, line):
            return SimpleNamespace(start_line=1, end_line=2, name="total")

    caplog.set_level(logging.INFO, logger="emend.worker.job")
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX], function_analyzer=FakeAnalyzer())

    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    assert len(calls) == 1
    assert "<related_context>" in deps.llm.prompts[0]
    records = [record.message for record in caplog.records if record.message.startswith("context stats")]
    assert len(records) == 1
    assert f"job={job_id}" in records[0] and "related_context=usage" in records[0]
    assert "related_sites=1" in records[0]
    assert "caller.py" not in records[0] and "value =" not in records[0]


async def test_branch_only_mode_pushes_without_pr(session_factory, make_deps, remote_repo_path):
    job_id, _ = await _seed(session_factory, mode=ProjectMode.branch_only)
    deps = make_deps([GOOD_FIX])

    assert await run_fix_job(job_id, deps) == JobState.BRANCH_PUSHED
    job, group, _ = await _load(session_factory, job_id)
    assert job.pr_url is None and job.finished_at is not None
    assert group.status == GroupStatus.branch_pushed
    assert job.branch in _remote_branches(remote_repo_path)
    assert deps.provider.prs == []


async def test_no_in_app_frames_needs_human(session_factory, make_deps, remote_repo_path):
    frames = [
        Frame(filename="/usr/lib/python3/site.py", lineno=1, in_app=False),
        Frame(filename="/srv/app/missing.py", lineno=3, in_app=True),
        Frame(filename="../../etc/passwd", lineno=1, in_app=True),
    ]
    job_id, _ = await _seed(session_factory, frames=frames)
    deps = make_deps([])

    assert await run_fix_job(job_id, deps) == JobState.NEEDS_HUMAN
    job, group, attempts = await _load(session_factory, job_id)
    assert job.failure_reason == "no in-app frames found in repository"
    assert job.finished_at is not None
    assert group.status == GroupStatus.open
    assert attempts == [] and deps.llm.prompts == []
    assert _remote_branches(remote_repo_path) == ["main"]
    assert not _worktree(deps, job_id).exists()


async def test_retries_after_bad_patch_then_succeeds(session_factory, make_deps):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([BAD_SEARCH, GOOD_FIX])

    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 2
    assert [a.n for a in attempts] == [1, 2]
    assert "search text not found" in attempts[0].error
    assert attempts[0].proposal is not None
    assert attempts[1].error is None
    # the failure was fed back to the LLM
    assert "<previous_attempt_error>" not in deps.llm.prompts[0]
    assert "search text not found" in deps.llm.prompts[1]
    assert "2" in deps.provider.prs[0]["body"]


async def test_garbage_llm_output_counts_as_failed_attempt(session_factory, make_deps):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GARBAGE, GOOD_FIX])

    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 2
    assert attempts[0].proposal is None
    assert attempts[0].patch_diff is None
    assert "not valid JSON" in attempts[0].error
    assert "not valid JSON" in deps.llm.prompts[1]


@pytest.mark.parametrize("model,metadata,usage,reason", [
    ("openai:gpt-4o", {"finish_reason": "length", "token_usage": {
        "prompt_tokens": 20, "completion_tokens": 4096,
        "completion_tokens_details": {"reasoning_tokens": 4096},
    }}, None, "length"),
    ("google_genai:gemini", {"finish_reason": "MAX_TOKENS"}, {
        "input_tokens": 20, "output_tokens": 4096,
        "output_token_details": {"reasoning": 4096},
    }, "max_tokens"),
    ("anthropic:claude", {"stop_reason": "end_turn", "usage": {
        "input_tokens": 20, "output_tokens": 4096,
    }}, None, "end_turn"),
])
async def test_llm_telemetry_log_and_empty_attempt(
    tmp_path, monkeypatch, caplog, model, metadata, usage, reason
):
    from emend.fixer import llm as llm_mod
    from emend.fixer.llm import EMPTY_RESPONSE_REASON, LangChainLLM
    from emend.worker import job as job_mod

    async def direct_to_thread(function, *args):
        return function(*args)

    monkeypatch.setattr(job_mod.asyncio, "to_thread", direct_to_thread)

    class Chat:
        def __init__(self):
            self.calls = 0

        async def ainvoke(self, prompt):
            self.calls += 1
            return SimpleNamespace(
                content="" if self.calls == 1 else GOOD_FIX,
                response_metadata=metadata,
                usage_metadata=usage,
            )

    chat = Chat()
    monkeypatch.setattr(llm_mod, "init_chat_model", lambda *a, **kw: chat)
    (tmp_path / "app.py").write_text("def total(xs):\n    return sum(xs) / 0\n")
    job_id = uuid.uuid4()
    resets = []
    attempts = []
    run = job_mod._JobRun.__new__(job_mod._JobRun)
    run.job_id = job_id
    run.worktree = tmp_path
    run.workspace = SimpleNamespace(
        reset=lambda worktree: resets.append(worktree), diff=lambda worktree: ""
    )
    run.project = SimpleNamespace(guardrail=lambda key: {
        "max_attempts": 2, "max_files": 5, "max_diff_lines": 200
    }[key])
    run.deps = SimpleNamespace(
        llm=LangChainLLM(model, max_tokens=4096),
        function_analyzer=None,
        max_context_chars=60_000,
    )

    async def attempt_history():
        return 0, None

    async def record_attempt(n, proposal, diff, error):
        attempts.append((n, proposal, diff, error))

    run._attempt_history = attempt_history
    run._record_attempt = record_attempt
    monkeypatch.setattr(job_mod, "apply_edits", lambda *args: [])
    caplog.set_level(logging.INFO, logger="emend.worker.job")

    event = ErrorEvent(
        exception_type="ZeroDivisionError", exception_value="division by zero",
        frames=[Frame(filename="app.py", lineno=2, function="total")],
    )
    result = await run._patch_loop(event)
    assert isinstance(result, tuple) and result[1] == 2
    assert len(attempts) == 2 and attempts[0][3].startswith(EMPTY_RESPONSE_REASON)
    assert "output_tokens=4096" in attempts[0][3]
    assert "max_output_tokens=4096" in attempts[0][3]
    assert ("raise LLM_MAX_OUTPUT_TOKENS" in attempts[0][3]) == (reason != "end_turn")
    assert resets == [tmp_path] and attempts[1][3] is None
    logs = [r.message for r in caplog.records if r.message.startswith("llm job=")]
    assert len(logs) == 2
    assert logs[0].startswith(f"llm job={job_id} attempt=1 model={model} finish_reason={reason} ")
    assert " in=20 out=4096 reasoning=" in logs[0]
    assert " max_out=4096 ms=" in logs[0]
    for attempt, line in enumerate(logs, 1):
        assert re.fullmatch(
            rf"llm job={job_id} attempt={attempt} model={re.escape(model)} "
            rf"finish_reason={reason} in=20 out=4096 "
            rf"reasoning={'-' if reason == 'end_turn' else 4096} max_out=4096 ms=\d+",
            line,
        )
    assert not any("### app.py" in log or "division by zero" in log or GOOD_FIX in log for log in logs)


async def test_syntax_error_triggers_retry(session_factory, make_deps, remote_repo_path):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([SYNTAX_ERROR, GOOD_FIX])

    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 2
    assert attempts[0].error.startswith("app.py:")
    assert str(deps.workspace_root) not in attempts[0].error
    assert attempts[0].error in deps.llm.prompts[1]
    # the broken attempt was reset before the good one: final file has no "/ ("
    content = _remote_file(remote_repo_path, job.branch, "app.py")
    assert "/ (" not in content and "max(len(xs), 1)" in content


async def test_all_attempts_fail_needs_human_nothing_pushed(
    session_factory, make_deps, remote_repo_path
):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([BAD_SEARCH, GARBAGE, SYNTAX_ERROR])

    assert await run_fix_job(job_id, deps) == JobState.NEEDS_HUMAN
    job, group, attempts = await _load(session_factory, job_id)
    assert job.attempts == 3 and len(attempts) == 3
    assert all(a.error for a in attempts)
    assert job.failure_reason
    assert job.branch is None and job.finished_at is not None
    assert group.status == GroupStatus.open
    assert _remote_branches(remote_repo_path) == ["main"]
    assert deps.provider.prs == []
    assert not _worktree(deps, job_id).exists()


async def test_max_attempts_guardrail_respected(session_factory, make_deps):
    job_id, group = await _seed(session_factory)
    async with session_factory() as s:
        await s.execute(
            update(Project).where(Project.id == group.project_id).values(
                guardrails={"max_attempts": 1}
            )
        )
        await s.commit()
    deps = make_deps([BAD_SEARCH])
    assert await run_fix_job(job_id, deps) == JobState.NEEDS_HUMAN
    job, _, _ = await _load(session_factory, job_id)
    assert job.attempts == 1


async def test_missing_base_branch_fails_cleanly(session_factory, make_deps, remote_repo_path):
    job_id, _ = await _seed(session_factory, base_branch="develop")
    deps = make_deps([])

    assert await run_fix_job(job_id, deps) == JobState.FAILED
    job, group, _ = await _load(session_factory, job_id)
    assert "base branch" in job.failure_reason
    assert job.failure_reason == "base branch 'develop' not found"
    assert AUTH_SECRET not in job.failure_reason
    assert job.finished_at is not None
    assert group.status == GroupStatus.open
    assert not _worktree(deps, job_id).exists()
    assert _remote_branches(remote_repo_path) == ["main"]


async def test_pr_creation_failure_after_push_keeps_branch(
    session_factory, make_deps, remote_repo_path
):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX], fail_open_pr=True)

    assert await run_fix_job(job_id, deps) == JobState.FAILED
    job, group, _ = await _load(session_factory, job_id)
    assert job.failure_reason.startswith("push succeeded but PR creation failed: ")
    assert "fake open_pull_request failure" in job.failure_reason
    assert job.branch and job.branch in _remote_branches(remote_repo_path)
    assert group.status == GroupStatus.open
    assert len(job.failure_reason) <= 500


async def test_locked_project_raises_deferred_and_keeps_queued(session_factory, make_deps):
    job_id, group = await _seed(session_factory)
    locker = InMemoryLocker()
    assert await locker.acquire(f"project:{group.project_id}", 60)
    deps = make_deps([GOOD_FIX], locker=locker)

    with pytest.raises(Deferred):
        await run_fix_job(job_id, deps)
    job, _, _ = await _load(session_factory, job_id)
    assert job.state == JobState.QUEUED
    assert deps.llm.prompts == []
    # still held by the original owner
    assert not await locker.acquire(f"project:{group.project_id}", 60)


async def test_lock_released_after_run(session_factory, make_deps):
    job_id, group = await _seed(session_factory)
    deps = make_deps([GOOD_FIX])
    await run_fix_job(job_id, deps)
    assert await deps.locker.acquire(f"project:{group.project_id}", 60)


async def test_cancelled_job_is_skipped(session_factory, make_deps):
    job_id, _ = await _seed(session_factory, job_state=JobState.CANCELLED)
    deps = make_deps([GOOD_FIX])

    assert await run_fix_job(job_id, deps) == JobState.CANCELLED
    assert deps.llm.prompts == []
    assert not (deps.workspace_root / "worktrees").exists()


async def test_job_changed_elsewhere_stops_processing(
    session_factory, make_deps, remote_repo_path, fake_llm_cls
):
    """R12: a conditional update that matches no row stops the worker."""
    job_id, _ = await _seed(session_factory)
    deps = make_deps([BAD_SEARCH])

    class HijackLLM(fake_llm_cls):
        async def complete(self, prompt):
            async with session_factory() as s:
                await s.execute(
                    update(FixJob).where(FixJob.id == job_id).values(
                        state=JobState.FAILED, failure_reason="changed elsewhere"
                    )
                )
                await s.commit()
            return await super().complete(prompt)

    deps.llm = HijackLLM([BAD_SEARCH, GOOD_FIX, GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.FAILED
    job, _, _ = await _load(session_factory, job_id)
    assert job.failure_reason == "changed elsewhere"
    assert len(deps.llm.prompts) == 1
    assert _remote_branches(remote_repo_path) == ["main"]
    assert not _worktree(deps, job_id).exists()


async def test_two_jobs_same_group_use_distinct_branches(
    session_factory, make_deps, remote_repo_path
):
    job1, group = await _seed(session_factory, mode=ProjectMode.branch_only)
    deps = make_deps([GOOD_FIX, GOOD_FIX])
    assert await run_fix_job(job1, deps) == JobState.BRANCH_PUSHED
    job2, _ = await _seed(session_factory, group=group)
    assert await run_fix_job(job2, deps) == JobState.BRANCH_PUSHED

    j1, _, _ = await _load(session_factory, job1)
    j2, _, _ = await _load(session_factory, job2)
    assert j1.branch != j2.branch
    assert j1.branch.startswith("emend/err-ffffffffffffffff-")
    assert j2.branch.startswith("emend/err-ffffffffffffffff-")
    branches = _remote_branches(remote_repo_path)
    assert j1.branch in branches and j2.branch in branches


async def test_in_memory_locker_ttl_and_release():
    locker = InMemoryLocker()
    assert await locker.acquire("k", 60)
    assert not await locker.acquire("k", 60)
    await locker.release("k")
    assert await locker.acquire("k", 60)
    assert await locker.acquire("other", 60)
    expired = InMemoryLocker()
    assert await expired.acquire("k", 0)
    assert await expired.acquire("k", 60)


class _FakeRedis:
    def __init__(self, set_result=True):
        self.set_result = set_result
        self.calls = []

    async def set(self, key, value, nx=False, ex=None):
        self.calls.append(("set", key, value, nx, ex))
        return self.set_result

    async def eval(self, script, numkeys, *args):
        self.calls.append(("eval", script, numkeys, *args))
        return 1


async def test_redis_locker_uses_set_nx_and_compare_and_delete():
    redis = _FakeRedis()
    locker = RedisLocker(redis)
    assert await locker.acquire("project:1", 1800)
    _, key, token, nx, ex = redis.calls[0]
    assert key == "project:1" and nx is True and ex == 1800 and len(token) >= 16
    await locker.release("project:1")
    op, script, numkeys, k, t = redis.calls[1]
    assert op == "eval" and numkeys == 1 and k == "project:1" and t == token
    assert "get" in script.lower() and "del" in script.lower()
    # a second acquire uses a fresh token
    await locker.acquire("project:1", 1800)
    assert redis.calls[2][2] != token


async def test_redis_locker_release_without_acquire_is_noop():
    redis = _FakeRedis(set_result=None)
    locker = RedisLocker(redis)
    assert not await locker.acquire("k", 10)
    await locker.release("k")
    assert [c[0] for c in redis.calls] == ["set"]


async def test_cancellation_mid_patching_fails_job_and_reraises(
    session_factory, make_deps, fake_llm_cls
):
    import asyncio

    job_id, group = await _seed(session_factory)
    deps = make_deps([])
    started = asyncio.Event()

    class SlowLLM(fake_llm_cls):
        async def complete(self, prompt):
            started.set()
            await asyncio.sleep(60)

    deps.llm = SlowLLM([])
    task = asyncio.create_task(run_fix_job(job_id, deps))
    await asyncio.wait_for(started.wait(), 60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    job, grp, _ = await _load(session_factory, job_id)
    assert job.state == JobState.FAILED
    assert job.failure_reason == "cancelled or timed out"
    assert job.finished_at is not None
    assert grp.status == GroupStatus.open
    assert not _worktree(deps, job_id).exists()
    assert await deps.locker.acquire(f"project:{group.project_id}", 60)


async def test_latest_event_is_used(session_factory, make_deps):
    from datetime import datetime, timedelta, timezone

    job_id, group = await _seed(session_factory)
    now = datetime.now(timezone.utc)
    async with session_factory() as s:
        events = ((now - timedelta(days=2), "old_func"), (now + timedelta(hours=1), "newest_func"))
        for when, fn in events:
            ev = ErrorEvent(
                exception_type="ZeroDivisionError",
                exception_value=fn,
                frames=[Frame(filename="/srv/app/app.py", lineno=2, function=fn)],
            )
            s.add(
                ErrorEventRow(
                    group_id=group.id, normalized=ev.model_dump(mode="json"), received_at=when
                )
            )
        await s.commit()
    deps = make_deps([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    assert "app.py:2 in newest_func" in deps.llm.prompts[0]
    assert "old_func" not in deps.llm.prompts[0]


async def test_construction_failure_releases_lock(session_factory, make_deps, monkeypatch):
    import emend.worker.job as job_mod

    job_id, group = await _seed(session_factory)
    deps = make_deps([])

    def boom(*a, **kw):
        raise RuntimeError("boom")

    monkeypatch.setattr(job_mod, "_JobRun", boom)
    with pytest.raises(RuntimeError):
        await run_fix_job(job_id, deps)
    assert await deps.locker.acquire(f"project:{group.project_id}", 60)


async def test_redis_locker_refuses_reacquire_on_same_instance():
    redis = _FakeRedis()
    locker = RedisLocker(redis)
    assert await locker.acquire("k", 10)
    token = redis.calls[0][2]
    # even if redis would accept (lock expired), this instance still holds a token
    assert not await locker.acquire("k", 10)
    assert len(redis.calls) == 1
    await locker.release("k")
    assert redis.calls[-1][-1] == token


async def test_cancel_right_after_state_commit_still_fails_job(session_factory, make_deps):
    """Cancel lands after a transition's commit but before the in-memory state update."""
    import asyncio
    import contextlib

    job_id, group = await _seed(session_factory)
    deps = make_deps([])
    hit = asyncio.Event()

    @contextlib.asynccontextmanager
    async def racing_factory():
        async with session_factory() as s:
            yield s
        if not hit.is_set():
            async with session_factory() as s2:
                state = (await s2.get(FixJob, job_id)).state
            if state == JobState.PREPARING:
                hit.set()
                await asyncio.sleep(60)

    deps.session_factory = racing_factory
    task = asyncio.create_task(run_fix_job(job_id, deps))
    await asyncio.wait_for(hit.wait(), 60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    job, grp, _ = await _load(session_factory, job_id)
    assert job.state == JobState.FAILED
    assert job.failure_reason == "cancelled or timed out"
    assert job.finished_at is not None
    assert grp.status == GroupStatus.open
    assert await deps.locker.acquire(f"project:{group.project_id}", 60)


async def test_cancel_with_stalled_db_does_not_hang(session_factory, make_deps, monkeypatch):
    import asyncio

    import emend.worker.job as job_mod

    monkeypatch.setattr(job_mod, "CANCEL_UPDATE_TIMEOUT_S", 0.2)
    job_id, _ = await _seed(session_factory)
    deps = make_deps([])
    started = asyncio.Event()
    unstall = asyncio.Event()

    class SlowLLM:
        async def complete(self, prompt):
            started.set()
            await asyncio.sleep(60)

    async def stalled_fail(self):
        await unstall.wait()

    deps.llm = SlowLLM()
    monkeypatch.setattr(job_mod._JobRun, "_fail_cancelled", stalled_fail)
    task = asyncio.create_task(run_fix_job(job_id, deps))
    await asyncio.wait_for(started.wait(), 60)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    unstall.set()  # let the orphaned shielded update finish cleanly
    await asyncio.sleep(0.05)


# -- final-review fixes ------------------------------------------------------


@pytest.mark.parametrize(
    "raw_fp",
    ["x" * 307, "has spaces ~tilde~ ../dots/.. @{at} ^caret: ?*[", "refs/heads/x.lock", "-dash"],
)
def test_branch_from_hostile_fingerprint_is_a_valid_ref(raw_fp):
    import uuid

    from emend.domain.error_event import compute_fingerprint
    from emend.worker.job import branch_name

    ev = ErrorEvent(exception_type="E", fingerprint=raw_fp)
    branch = branch_name(compute_fingerprint(ev), uuid.uuid4())
    assert branch.startswith("emend/err-") and len(branch) <= 255
    subprocess.run(["git", "check-ref-format", "--branch", branch], check=True, capture_output=True)


@pytest.mark.parametrize("external_id", ["a b~c..d", "../../x", "a@{b}^c:d?e*f[g", ""])
def test_branch_name_sanitizes_unexpected_external_ids(external_id):
    import uuid

    from emend.worker.job import branch_name

    branch = branch_name(external_id, uuid.uuid4())
    subprocess.run(["git", "check-ref-format", "--branch", branch], check=True, capture_output=True)


def test_branch_name_keeps_hex_external_id():
    import uuid

    from emend.worker.job import branch_name

    jid = uuid.uuid4()
    assert branch_name("0123456789abcdef" * 2, jid) == f"emend/err-0123456789abcdef-{jid.hex[:8]}"


async def test_unexpected_error_logs_redacted_traceback(
    session_factory, make_deps, fake_llm_cls, caplog
):
    import logging

    job_id, _ = await _seed(session_factory)
    deps = make_deps([])

    class ExplodingLLM(fake_llm_cls):
        async def complete(self, prompt):
            raise RuntimeError(f"kaboom Authorization: Basic {AUTH_SECRET}")

    deps.llm = ExplodingLLM([])
    with caplog.at_level(logging.ERROR, logger="emend.worker.job"):
        assert await run_fix_job(job_id, deps) == JobState.FAILED
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert errors, "unexpected failure must be logged at ERROR"
    text = "\n".join(r.getMessage() for r in errors)
    assert "Traceback" in text and "RuntimeError" in text and "kaboom" in text
    assert AUTH_SECRET not in caplog.text
    assert all(r.exc_info is None for r in errors)
    job, grp, _ = await _load(session_factory, job_id)
    assert job.failure_reason == "unexpected error: RuntimeError"
    assert grp.status == GroupStatus.open


def test_lock_ttl_outlives_job_timeout():
    from emend.worker import arq_app
    from emend.worker.job import LOCK_TTL_S

    ws = arq_app.WorkerSettings
    assert LOCK_TTL_S > ws.job_timeout
    # deferral window must outlast a lock held by a job that runs to its timeout
    assert ws.max_tries * arq_app.DEFER_S > LOCK_TTL_S


@pytest.mark.parametrize("state", [JobState.PREPARING, JobState.PATCHING, JobState.PUSHING])
async def test_fail_interrupted_job_fails_active_job_and_reopens_group(
    session_factory, make_deps, state
):
    from emend.worker.job import fail_interrupted_job

    job_id, _ = await _seed(session_factory, job_state=state)
    deps = make_deps([])
    assert await fail_interrupted_job(job_id, deps) is True
    job, grp, _ = await _load(session_factory, job_id)
    assert job.state == JobState.FAILED
    assert job.failure_reason == "worker interrupted"
    assert job.finished_at is not None
    assert grp.status == GroupStatus.open


@pytest.mark.parametrize(
    "state", [JobState.QUEUED, JobState.PR_OPENED, JobState.FAILED, JobState.CANCELLED]
)
async def test_fail_interrupted_job_leaves_queued_and_terminal_jobs(
    session_factory, make_deps, state
):
    from emend.worker.job import fail_interrupted_job

    job_id, _ = await _seed(session_factory, job_state=state)
    deps = make_deps([])
    assert await fail_interrupted_job(job_id, deps) is False
    job, grp, _ = await _load(session_factory, job_id)
    assert job.state == state
    assert grp.status == GroupStatus.fixing


async def test_fail_interrupted_job_removes_dead_worktree(session_factory, make_deps):
    from emend.gitops.workspace import GitWorkspace
    from emend.worker.job import branch_name, fail_interrupted_job

    job_id, group = await _seed(session_factory, job_state=JobState.PATCHING)
    deps = make_deps([])
    # Simulate the dead try: mirror + worktree left behind.
    ws = GitWorkspace(deps.workspace_root, deps.provider.clone_url("acme/demo"), None)
    ws.ensure_mirror()
    path, _ = ws.add_worktree(job_id, "main", branch_name(group.external_id, job_id))
    assert path.exists()
    assert await fail_interrupted_job(job_id, deps) is True
    assert not path.exists()


# -- LLM temporarily unavailable -> deferral ---------------------------------------


def _rate_limited(retry_after=45):
    return LLMTemporarilyUnavailable(
        retry_after, "rate limited (ResourceExhausted: 429 quota)", "rate limited"
    )


async def test_llm_unavailable_defers_job_without_consuming_attempt(
    session_factory, make_deps, caplog
):
    job_id, group = await _seed(session_factory)
    deps = make_deps([_rate_limited(45)])

    with caplog.at_level("INFO", logger="emend.worker.job"):
        with pytest.raises(Deferred) as ei:
            await run_fix_job(job_id, deps)

    assert ei.value.delay_s == 45
    assert ei.value.reason == "LLM unavailable: deferred too long (rate limited)"
    job, grp, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.QUEUED
    assert job.attempts == 0 and attempts == []
    assert job.failure_reason is None and job.finished_at is None
    assert grp.status == GroupStatus.fixing
    assert not _worktree(deps, job_id).exists()
    assert await deps.locker.acquire(f"project:{group.project_id}", 60)
    await deps.locker.release(f"project:{group.project_id}")
    msgs = [r.getMessage() for r in caplog.records if r.name == "emend.worker.job"]
    assert any("LLM temporarily unavailable, retry in 45s" in m and "rate limited" in m for m in msgs)
    assert not any("return sum(xs)" in m for m in msgs)  # the prompt is never logged

    # The next try (LLM back) runs the full pipeline to a PR.
    deps.llm = type(deps.llm)([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, grp, attempts = await _load(session_factory, job_id)
    assert job.attempts == 1 and [a.n for a in attempts] == [1]
    assert job.failure_reason is None and grp.status == GroupStatus.pr_open


async def test_llm_unavailable_after_failed_attempt_resumes_budget(session_factory, make_deps):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([BAD_SEARCH, _rate_limited(None)])

    with pytest.raises(Deferred) as ei:
        await run_fix_job(job_id, deps)
    assert ei.value.delay_s == 60
    job, _, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.QUEUED and job.attempts == 1 and len(attempts) == 1

    # Resumes at attempt 2 with the previous error fed back; budget (3) is shared.
    deps.llm = type(deps.llm)([SYNTAX_ERROR, BAD_SEARCH, GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.NEEDS_HUMAN
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 3 and [a.n for a in attempts] == [1, 2, 3]
    assert len(deps.llm.prompts) == 2  # only attempts 2 and 3 were left
    assert "search text not found" in deps.llm.prompts[0]


async def test_llm_unavailable_on_changed_job_does_not_defer(
    session_factory, make_deps, monkeypatch
):
    job_id, _ = await _seed(session_factory)

    class CancelThenUnavailable:
        prompts: list[str] = []

        async def complete(self, prompt):
            async with session_factory() as s:
                await s.execute(
                    update(FixJob).where(FixJob.id == job_id).values(state=JobState.CANCELLED)
                )
                await s.commit()
            raise _rate_limited(30)

    deps = make_deps([])
    deps.llm = CancelThenUnavailable()
    assert await run_fix_job(job_id, deps) == JobState.CANCELLED
    assert not _worktree(deps, job_id).exists()


@pytest.mark.parametrize(
    "retry_after, delay", [(5, 10), (9.9, 10), (45.4, 45), (9999, 600), (None, 60), (0, 10)]
)
def test_llm_defer_delay_is_clamped(retry_after, delay):
    assert llm_defer_delay(retry_after) == delay


# -- LLM call timeouts defer without consuming an attempt ---------------------------


def _timed_out(n=300):
    return LLMTemporarilyUnavailable(None, "timed out (TimeoutError)", "timed out", timeout_s=n)


def _overloaded():
    return LLMTemporarilyUnavailable(
        None, "provider overloaded (ServiceUnavailable)", "provider overloaded"
    )


async def _set_max_attempts(session_factory, group, n):
    async with session_factory() as s:
        await s.execute(
            update(Project).where(Project.id == group.project_id).values(guardrails={"max_attempts": n})
        )
        await s.commit()


async def test_first_timeout_defers_without_recording_attempt(session_factory, make_deps):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([_timed_out(300)])
    with pytest.raises(Deferred) as ei:
        await run_fix_job(job_id, deps)
    assert ei.value.delay_s == llm_defer_delay(None) == 60
    job, grp, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.QUEUED and job.attempts == 0
    assert attempts == []
    assert grp.status == GroupStatus.fixing


async def test_timeouts_after_patch_failure_keep_deferring(session_factory, make_deps):
    job_id, group = await _seed(session_factory)
    await _set_max_attempts(session_factory, group, 2)
    deps = make_deps([BAD_SEARCH, _timed_out(300)])
    with pytest.raises(Deferred) as first:
        await run_fix_job(job_id, deps)
    assert first.value.delay_s == llm_defer_delay(None)
    job, grp, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.QUEUED and job.attempts == 1
    assert [a.n for a in attempts] == [1]
    assert "search text not found" in attempts[0].error
    assert grp.status == GroupStatus.fixing

    deps.llm = type(deps.llm)([_timed_out(300)])
    with pytest.raises(Deferred) as second:
        await run_fix_job(job_id, deps)
    assert second.value.delay_s == llm_defer_delay(None)
    job, grp, attempts = await _load(session_factory, job_id)
    assert job.state == JobState.QUEUED and job.attempts == 1
    assert [a.n for a in attempts] == [1]
    assert job.failure_reason is None and job.finished_at is None
    assert grp.status == GroupStatus.fixing
    assert not _worktree(deps, job_id).exists()


async def test_overload_does_not_consume_attempt(session_factory, make_deps):
    job_id, group = await _seed(session_factory)
    await _set_max_attempts(session_factory, group, 2)
    deps = make_deps([_overloaded()])
    with pytest.raises(Deferred):
        await run_fix_job(job_id, deps)
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 0 and attempts == []


async def test_timeout_then_success_uses_first_attempt(session_factory, make_deps):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([_timed_out()])
    with pytest.raises(Deferred):
        await run_fix_job(job_id, deps)
    deps.llm = type(deps.llm)([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 1 and [a.n for a in attempts] == [1]
    assert attempts[0].error is None
    assert "<previous_attempt_error>" not in deps.llm.prompts[0]
    assert "timed out" not in deps.llm.prompts[0]


async def test_patch_error_before_timeout_is_preserved_on_resume(session_factory, make_deps):
    job_id, _ = await _seed(session_factory)
    deps = make_deps([BAD_SEARCH, _timed_out()])
    with pytest.raises(Deferred):
        await run_fix_job(job_id, deps)
    deps.llm = type(deps.llm)([GOOD_FIX])
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    job, _, attempts = await _load(session_factory, job_id)
    assert job.attempts == 2 and [a.n for a in attempts] == [1, 2]
    prompt = deps.llm.prompts[0]
    assert "search text not found" in prompt  # the real patch error is still fed back
    assert "timed out" not in prompt


async def test_max_context_chars_is_passed_to_build_context(session_factory, make_deps, monkeypatch):
    from emend.worker import job as job_mod

    seen = []
    real = job_mod.build_context_ex
    monkeypatch.setattr(
        job_mod,
        "build_context_ex",
        lambda w, f, analyzer=None, max_chars=60_000: seen.append(max_chars)
        or real(w, f, analyzer, max_chars),
    )
    job_id, _ = await _seed(session_factory)
    deps = make_deps([GOOD_FIX])
    deps.max_context_chars = 7_000
    assert await run_fix_job(job_id, deps) == JobState.PR_OPENED
    assert seen == [7_000]
