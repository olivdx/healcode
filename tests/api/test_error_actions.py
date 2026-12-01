import uuid
from datetime import datetime, timezone

from sqlalchemy import select

from healcode.db.models import ErrorGroup, FixJob, GroupStatus, JobState, Project
from healcode.domain.error_event import ErrorEvent
from healcode.ingest.service import ingest_event


async def _set_status(ctx, status, gid=None):
    async with ctx.session_factory() as s:
        g = await s.get(ErrorGroup, gid or ctx.gid)
        g.status = status
        await s.commit()


async def _status(ctx):
    async with ctx.session_factory() as s:
        return (await s.get(ErrorGroup, ctx.gid)).status


def _url(ctx, action, pid=None, gid=None):
    return f"/projects/{pid or ctx.pid}/errors/{gid or ctx.gid}/{action}"


async def test_ignore_open_group(ctx):
    r = await ctx.client.post(_url(ctx, "ignore"), headers=ctx.member_h)
    assert r.status_code == 200
    assert r.json()["status"] == "ignored"
    assert await _status(ctx) == GroupStatus.ignored


async def test_ignore_conflicts_when_active_job(ctx):
    await ctx.make_job(JobState.ANALYZING)
    r = await ctx.client.post(_url(ctx, "ignore"), headers=ctx.member_h)
    assert r.status_code == 409
    assert await _status(ctx) == GroupStatus.open


async def test_reopen_pr_open_group_then_ingest_queues_again(ctx):
    event = ErrorEvent.model_validate(
        {
            "exception": {"type": "ValueError", "value": "boom"},
            "stacktrace": [{"filename": "app/a.py", "lineno": 3, "function": "f"}],
        }
    )
    calls = []

    async def enqueue(job_id):
        calls.append(job_id)

    now = datetime.now(timezone.utc)
    async with ctx.session_factory() as s:
        project = await s.get(Project, ctx.pid)
        res = await ingest_event(s, project, event, enqueue, now)
        assert res.status == "queued"
        job = (await s.execute(select(FixJob))).scalar_one()
        job.state = JobState.PR_OPENED
        group = await s.get(ErrorGroup, job.group_id)
        group.status = GroupStatus.pr_open
        await s.commit()
        gid = group.id
        job_id = job.id
    calls.clear()

    async with ctx.session_factory() as s:
        res = await ingest_event(s, project, event, enqueue, now)
        assert (res.status, res.reason) == ("skipped", "in_progress")

    r = await ctx.client.post(_url(ctx, "reopen", gid=gid), headers=ctx.member_h)
    assert r.status_code == 200 and r.json()["status"] == "open"

    async with ctx.session_factory() as s:
        # Terminal job from the first round must not block a new one.
        assert (await s.get(FixJob, job_id)).state not in {JobState.QUEUED}
        res = await ingest_event(s, project, event, enqueue, now)
    assert res.status == "queued"
    assert len(calls) == 1


async def test_reopen_ignored_group(ctx):
    await _set_status(ctx, GroupStatus.ignored)
    r = await ctx.client.post(_url(ctx, "reopen"), headers=ctx.member_h)
    assert r.status_code == 200 and r.json()["status"] == "open"


async def test_reopen_from_open_409(ctx):
    r = await ctx.client.post(_url(ctx, "reopen"), headers=ctx.member_h)
    assert r.status_code == 409


async def test_ignore_from_non_open_409(ctx):
    await _set_status(ctx, GroupStatus.pr_open)
    r = await ctx.client.post(_url(ctx, "ignore"), headers=ctx.member_h)
    assert r.status_code == 409


async def test_group_of_other_project_404(ctx):
    for action in ("ignore", "reopen"):
        r = await ctx.client.post(_url(ctx, action, pid=ctx.other_pid), headers=ctx.member_h)
        assert r.status_code == 404
    r = await ctx.client.post(_url(ctx, "ignore", gid=uuid.uuid4()), headers=ctx.member_h)
    assert r.status_code == 404
    r = await ctx.client.post(_url(ctx, "ignore", pid=uuid.uuid4()), headers=ctx.member_h)
    assert r.status_code == 404


async def test_requires_auth(ctx):
    r = await ctx.client.post(_url(ctx, "ignore"))
    assert r.status_code in (401, 403)
