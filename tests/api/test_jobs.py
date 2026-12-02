import uuid
from datetime import datetime, timedelta, timezone

from healcode.db.models import ErrorGroup, FixJob, GroupStatus, JobAttempt, JobState


async def _group(ctx, gid=None):
    async with ctx.session_factory() as s:
        return await s.get(ErrorGroup, gid or ctx.gid)


async def test_list_jobs_newest_first(ctx):
    now = datetime.now(timezone.utc)
    old = await ctx.make_job(JobState.FAILED, created_at=now - timedelta(hours=3))
    new = await ctx.make_job(JobState.FAILED, created_at=now - timedelta(hours=1))
    r = await ctx.client.get(f"/projects/{ctx.pid}/jobs", headers=ctx.member_h)
    assert r.status_code == 200
    assert [j["id"] for j in r.json()] == [str(new), str(old)]


async def test_get_job_includes_attempts(ctx):
    jid = await ctx.make_job(JobState.FAILED)
    async with ctx.session_factory() as s:
        s.add(JobAttempt(job_id=jid, n=1, error="bad"))
        await s.commit()
    r = await ctx.client.get(f"/jobs/{jid}", headers=ctx.member_h)
    assert r.status_code == 200
    assert r.json()["attempts_detail"][0]["n"] == 1
    assert (await ctx.client.get(f"/jobs/{uuid.uuid4()}", headers=ctx.member_h)).status_code == 404


async def test_manual_fix_creates_job_and_enqueues(ctx):
    r = await ctx.client.post(
        f"/projects/{ctx.pid}/errors/{ctx.gid}/fix", headers=ctx.member_h
    )
    assert r.status_code == 202
    assert [str(j) for j in ctx.enqueued] == [r.json()["id"]]
    assert (await _group(ctx)).status == GroupStatus.fixing


async def test_manual_fix_conflicts_when_job_active_409(ctx):
    await ctx.make_job(JobState.ANALYZING)
    r = await ctx.client.post(
        f"/projects/{ctx.pid}/errors/{ctx.gid}/fix", headers=ctx.member_h
    )
    assert r.status_code == 409 and ctx.enqueued == []


async def test_manual_fix_409_when_pr_open_and_404s(ctx):
    async with ctx.session_factory() as s:
        g = await s.get(ErrorGroup, ctx.gid)
        g.status = GroupStatus.pr_open
        await s.commit()
    url = f"/projects/{ctx.pid}/errors/{ctx.gid}/fix"
    assert (await ctx.client.post(url, headers=ctx.member_h)).status_code == 409
    wrong = f"/projects/{ctx.other_pid}/errors/{ctx.gid}/fix"
    assert (await ctx.client.post(wrong, headers=ctx.member_h)).status_code == 404
    unknown = f"/projects/{ctx.pid}/errors/{uuid.uuid4()}/fix"
    assert (await ctx.client.post(unknown, headers=ctx.member_h)).status_code == 404


async def test_manual_fix_enqueue_failure_503(ctx):
    ctx.fail_enqueue = True
    r = await ctx.client.post(
        f"/projects/{ctx.pid}/errors/{ctx.gid}/fix", headers=ctx.member_h
    )
    assert r.status_code == 503
    assert (await _group(ctx)).status == GroupStatus.open


async def test_retry_ignores_cooldown(ctx):
    jid = await ctx.make_job(
        JobState.FAILED, finished_at=datetime.now(timezone.utc), failure_reason="x"
    )
    r = await ctx.client.post(f"/jobs/{jid}/retry", headers=ctx.member_h)
    assert r.status_code == 202
    assert r.json()["id"] != str(jid)
    assert len(ctx.enqueued) == 1


async def test_retry_conflicts_when_active_409(ctx):
    jid = await ctx.make_job(JobState.FAILED)
    await ctx.make_job(JobState.QUEUED)
    r = await ctx.client.post(f"/jobs/{jid}/retry", headers=ctx.member_h)
    assert r.status_code == 409


async def test_cancel_only_queued(ctx):
    active = await ctx.make_job(JobState.PATCHING)
    r = await ctx.client.post(f"/jobs/{active}/cancel", headers=ctx.member_h)
    assert r.status_code == 409
    async with ctx.session_factory() as s:
        g = await s.get(ErrorGroup, ctx.gid)
        g.status = GroupStatus.fixing
        j = await s.get(FixJob, active)
        j.state = JobState.QUEUED
        await s.commit()
    r = await ctx.client.post(f"/jobs/{active}/cancel", headers=ctx.member_h)
    assert r.status_code == 200 and r.json()["state"] == "CANCELLED"
    assert r.json()["finished_at"] is not None
    assert (await _group(ctx)).status == GroupStatus.open
    again = await ctx.client.post(f"/jobs/{active}/cancel", headers=ctx.member_h)
    assert again.status_code == 409


async def test_db_rejects_second_active_job_for_group(ctx):
    import pytest
    from sqlalchemy.exc import IntegrityError

    await ctx.make_job(JobState.QUEUED)
    with pytest.raises(IntegrityError):
        await ctx.make_job(JobState.PATCHING)
    await ctx.make_job(JobState.FAILED)  # inactive states are unconstrained


async def test_concurrent_manual_fix_one_202_one_409(ctx, monkeypatch):
    import asyncio

    from healcode.ingest import service

    barrier = asyncio.Barrier(2)

    async def hook():
        await barrier.wait()

    monkeypatch.setattr(service, "_before_job_insert", hook)
    url = f"/projects/{ctx.pid}/errors/{ctx.gid}/fix"
    r1, r2 = await asyncio.gather(
        ctx.client.post(url, headers=ctx.member_h),
        ctx.client.post(url, headers=ctx.member_h),
    )
    assert sorted([r1.status_code, r2.status_code]) == [202, 409]
    assert len(ctx.enqueued) == 1
    async with ctx.session_factory() as s:
        from sqlalchemy import func, select

        n = (await s.execute(select(func.count()).select_from(FixJob))).scalar_one()
        assert n == 1


async def test_cancel_loses_race_with_worker_409(ctx, monkeypatch):
    from healcode.api import jobs as jobs_mod

    jid = await ctx.make_job(JobState.QUEUED)
    async with ctx.session_factory() as s:
        g = await s.get(ErrorGroup, ctx.gid)
        g.status = GroupStatus.fixing
        await s.commit()

    async def hook():
        async with ctx.session_factory() as s:
            j = await s.get(FixJob, jid)
            j.state = JobState.PREPARING
            await s.commit()

    monkeypatch.setattr(jobs_mod, "_before_cancel_update", hook)
    r = await ctx.client.post(f"/jobs/{jid}/cancel", headers=ctx.member_h)
    assert r.status_code == 409
    async with ctx.session_factory() as s:
        assert (await s.get(FixJob, jid)).state == JobState.PREPARING
    assert (await _group(ctx)).status == GroupStatus.fixing


async def test_list_pagination_bounds(ctx):
    for _ in range(3):
        await ctx.make_job(JobState.FAILED)
    base = f"/projects/{ctx.pid}/jobs"
    r = await ctx.client.get(base, params={"limit": 2}, headers=ctx.member_h)
    assert len(r.json()) == 2
    r = await ctx.client.get(base, params={"limit": 2, "offset": 2}, headers=ctx.member_h)
    assert len(r.json()) == 1
    for bad in ({"limit": 0}, {"limit": 201}, {"offset": -1}):
        for path in (base, f"/projects/{ctx.pid}/errors"):
            r = await ctx.client.get(path, params=bad, headers=ctx.member_h)
            assert r.status_code == 422, (path, bad)
