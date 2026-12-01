import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select

from healcode.db.models import (
    ErrorEvent as ErrorEventRow,
    ErrorGroup,
    FixJob,
    GroupStatus,
    JobState,
    Project,
)
from healcode.domain.error_event import ErrorEvent, compute_fingerprint
from healcode.ingest import service
from healcode.ingest.service import hash_ingest_key, ingest_event, new_ingest_key

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


class Recorder:
    def __init__(self):
        self.calls = []

    async def __call__(self, job_id):
        self.calls.append(job_id)


def make_event(**kw) -> ErrorEvent:
    data = {
        "exception": {"type": "ValueError", "value": "boom"},
        "stacktrace": [{"filename": "app/a.py", "lineno": 3, "function": "f"}],
    }
    data.update(kw)
    return ErrorEvent.model_validate(data)


async def make_project(session_factory, **guardrails) -> Project:
    async with session_factory() as s:
        p = Project(
            name="p",
            github_installation_id=1,
            repo_full_name="o/r",
            base_branch="main",
            guardrails=guardrails,
            ingest_key_hash=hash_ingest_key("k"),
        )
        s.add(p)
        await s.commit()
        return p


def test_key_helpers():
    assert len(hash_ingest_key("a")) == 64
    assert new_ingest_key() != new_ingest_key()


async def test_new_error_creates_group_job_and_enqueues(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert res.status == "queued" and res.job_id is not None and res.reason is None
    assert rec.calls == [res.job_id]
    group = (await session.execute(select(ErrorGroup))).scalar_one()
    assert group.source == "generic"
    assert group.title == "ValueError: boom"
    assert group.status == GroupStatus.fixing
    assert group.event_count == 1
    assert group.last_seen == NOW
    ev = (await session.execute(select(ErrorEventRow))).scalar_one()
    assert ev.normalized["exception_type"] == "ValueError"
    job = (await session.execute(select(FixJob))).scalar_one()
    assert job.id == res.job_id and job.state == JobState.QUEUED


async def test_duplicate_while_active_is_skipped_in_progress(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    await ingest_event(session, project, make_event(), rec, NOW)
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert (res.status, res.reason, res.job_id) == ("skipped", "in_progress", None)
    group = (await session.execute(select(ErrorGroup))).scalar_one()
    assert group.event_count == 2
    assert (await session.execute(select(func.count()).select_from(FixJob))).scalar_one() == 1
    assert len(rec.calls) == 1


async def test_ignored_group_is_skipped(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    await ingest_event(session, project, make_event(), rec, NOW)
    group = (await session.execute(select(ErrorGroup))).scalar_one()
    group.status = GroupStatus.ignored
    job = (await session.execute(select(FixJob))).scalar_one()
    job.state = JobState.CANCELLED
    await session.commit()
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert (res.status, res.reason) == ("skipped", "ignored")


async def _fail_job(session, finished_at, state=JobState.FAILED):
    job = (await session.execute(select(FixJob))).scalar_one()
    job.state = state
    job.finished_at = finished_at
    group = (await session.execute(select(ErrorGroup))).scalar_one()
    group.status = GroupStatus.open
    await session.commit()


async def test_failed_within_cooldown_is_skipped(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    await ingest_event(session, project, make_event(), rec, NOW)
    await _fail_job(session, NOW - timedelta(hours=1))
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert (res.status, res.reason) == ("skipped", "cooldown")


async def test_needs_human_within_cooldown_is_skipped(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    await ingest_event(session, project, make_event(), rec, NOW)
    await _fail_job(session, NOW - timedelta(hours=1), JobState.NEEDS_HUMAN)
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert (res.status, res.reason) == ("skipped", "cooldown")


async def test_after_cooldown_creates_new_job(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    await ingest_event(session, project, make_event(), rec, NOW)
    await _fail_job(session, NOW - timedelta(hours=25))
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert res.status == "queued"
    assert (await session.execute(select(func.count()).select_from(FixJob))).scalar_one() == 2


async def test_budget_exceeded_is_skipped(session, session_factory):
    project = await make_project(session_factory, max_jobs_per_day=2)
    rec = Recorder()
    for i in range(2):
        res = await ingest_event(session, project, make_event(fingerprint=f"fp{i}"), rec, NOW)
        assert res.status == "queued"
    res = await ingest_event(session, project, make_event(fingerprint="fp2"), rec, NOW)
    assert (res.status, res.reason) == ("skipped", "budget")
    assert len(rec.calls) == 2


async def test_concurrent_duplicate_ingest_creates_one_job(session_factory, monkeypatch, caplog):
    project = await make_project(session_factory)
    rec = Recorder()
    event = make_event()
    barrier = asyncio.Barrier(2)
    reached_insert = []

    async def hook():
        reached_insert.append(1)
        await barrier.wait()

    # Both callers have read "no group" before either inserts.
    monkeypatch.setattr(service, "_before_group_insert", hook)

    async def run():
        async with session_factory() as s:
            return await ingest_event(s, project, event, rec, NOW)

    caplog.set_level("INFO", logger="healcode.ingest.service")
    results = await asyncio.gather(run(), run())
    assert len(reached_insert) == 2
    assert any("ingest race" in r.message for r in caplog.records)  # IntegrityError path ran
    assert sorted(r.status for r in results) == ["queued", "skipped"]
    assert [r.reason for r in results if r.status == "skipped"] == ["in_progress"]
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(FixJob))).scalar_one() == 1
        group = (await s.execute(select(ErrorGroup))).scalar_one()
        assert group.event_count == 2
        assert group.external_id == compute_fingerprint(event)
    assert len(rec.calls) == 1


async def test_race_with_project_attached_to_session_does_not_crash(session_factory, monkeypatch):
    project = await make_project(session_factory, max_jobs_per_day=0)
    rec = Recorder()
    event = make_event()
    barrier = asyncio.Barrier(2)

    async def hook():
        await barrier.wait()

    monkeypatch.setattr(service, "_before_group_insert", hook)

    async def run():
        async with session_factory() as s:
            attached = await s.get(Project, project.id)
            return await ingest_event(s, attached, event, rec, NOW)

    results = await asyncio.gather(run(), run())
    assert [(r.status, r.reason) for r in results] == [("skipped", "budget")] * 2
    async with session_factory() as s:
        group = (await s.execute(select(ErrorGroup))).scalar_one()
        assert group.event_count == 2


async def test_ingest_job_conflict_maps_to_skipped_in_progress(session_factory, monkeypatch):
    project = await make_project(session_factory)
    rec = Recorder()

    holder = {}

    async def hook():
        # Simulate a concurrent writer's active job being visible at insert time
        # (same session: SQLite cannot hold two writers).
        s = holder["s"]
        group = (await s.execute(select(ErrorGroup))).scalar_one()
        s.add(FixJob(group_id=group.id, project_id=project.id, state=JobState.QUEUED))
        await s.flush()

    monkeypatch.setattr(service, "_before_job_insert", hook)
    async with session_factory() as s:
        holder["s"] = s
        result = await ingest_event(s, project, make_event(), rec, NOW)
    assert (result.status, result.reason) == ("skipped", "in_progress")
    assert rec.calls == []
    async with session_factory() as s:
        assert (await s.execute(select(func.count()).select_from(FixJob))).scalar_one() == 1


async def test_cancelled_jobs_do_not_burn_daily_budget(session, session_factory):
    """R10: a Redis outage (enqueue fails -> CANCELLED, sender retries) keeps the budget."""
    project = await make_project(session_factory, max_jobs_per_day=2)

    async def failing_enqueue(job_id):
        raise ConnectionError("redis down")

    for i in range(5):  # well past max_jobs_per_day
        try:
            await ingest_event(session, project, make_event(), failing_enqueue, NOW)
        except service.EnqueueError:
            pass
        else:
            raise AssertionError("expected EnqueueError")

    jobs = (await session.execute(select(FixJob))).scalars().all()
    assert len(jobs) == 5
    assert all(j.state == JobState.CANCELLED for j in jobs)
    assert all(j.finished_at is not None for j in jobs)

    rec = Recorder()
    res = await ingest_event(session, project, make_event(), rec, NOW)
    assert res.status == "queued"
    assert rec.calls == [res.job_id]


async def test_hostile_client_fingerprint_stored_as_32_hex(session, session_factory):
    project = await make_project(session_factory)
    rec = Recorder()
    raw = "a b~c/../" + "z" * 300
    res = await ingest_event(session, project, make_event(fingerprint=raw), rec, NOW)
    assert res.status == "queued"
    group = (await session.execute(select(ErrorGroup))).scalar_one()
    assert len(group.external_id) == 32
    assert set(group.external_id) <= set("0123456789abcdef")
    # same client fingerprint dedups into the same group
    res2 = await ingest_event(session, project, make_event(fingerprint=raw), rec, NOW)
    assert (res2.status, res2.reason) == ("skipped", "in_progress")
    assert (await session.execute(select(func.count()).select_from(ErrorGroup))).scalar_one() == 1
