import uuid

import pytest
from arq import Retry

from healcode.db.models import JobState
from healcode.worker import arq_app
from healcode.worker.job import Deferred


async def test_fix_job_returns_final_state_value(monkeypatch):
    seen = {}

    async def fake_run(job_id, deps):
        seen["args"] = (job_id, deps)
        return JobState.PR_OPENED

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    jid = uuid.uuid4()
    out = await arq_app.fix_job({"deps": "D"}, str(jid))
    assert out == JobState.PR_OPENED.value
    assert seen["args"] == (jid, "D")


async def test_fix_job_turns_deferred_into_retry(monkeypatch):
    async def fake_run(job_id, deps):
        raise Deferred("project:x")

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    with pytest.raises(Retry) as ei:
        await arq_app.fix_job({"deps": None}, str(uuid.uuid4()))
    assert ei.value.defer_score == 30 * 1000


async def test_enqueue_fix_job_uses_stable_job_id_and_tolerates_duplicates(monkeypatch):
    calls = []

    class Pool:
        async def enqueue_job(self, name, *args, **kw):
            calls.append((name, args, kw))
            return None  # arq: duplicate job id

    async def fake_pool():
        return Pool()

    monkeypatch.setattr(arq_app, "_get_pool", fake_pool)
    jid = uuid.uuid4()
    await arq_app.enqueue_fix_job(jid)
    assert calls == [("fix_job", (str(jid),), {"_job_id": f"fix:{jid}"})]


def test_worker_settings_limits():
    ws = arq_app.WorkerSettings
    assert ws.functions == [arq_app.fix_job]
    assert (ws.max_jobs, ws.job_timeout, ws.max_tries) == (4, 1800, 80)


async def test_close_enqueue_pool_closes_and_resets(monkeypatch):
    closed = []

    class Pool:
        async def aclose(self):
            closed.append(1)

    monkeypatch.setattr(arq_app, "_pool", Pool())
    await arq_app.close_enqueue_pool()
    assert arq_app._pool is None and closed == [1]
    await arq_app.close_enqueue_pool()
    assert closed == [1]


async def test_last_try_deferral_cancels_job_and_reopens_group(monkeypatch, session_factory):
    from healcode.db.models import ErrorGroup, FixJob, GroupStatus, Project
    from types import SimpleNamespace

    async with session_factory() as s:
        p = Project(name="p", github_installation_id=1, repo_full_name="o/r",
                    base_branch="main", ingest_key_hash="h")
        s.add(p)
        await s.flush()
        g = ErrorGroup(project_id=p.id, source="generic", external_id="f", title="t",
                       status=GroupStatus.fixing, event_count=1)
        s.add(g)
        await s.flush()
        j = FixJob(group_id=g.id, project_id=p.id, state=JobState.QUEUED)
        s.add(j)
        await s.commit()
        jid, gid = j.id, g.id

    async def fake_run(job_id, deps):
        raise Deferred("k")

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    deps = SimpleNamespace(session_factory=session_factory)
    # Not the last try: Retry, nothing changes.
    with pytest.raises(Retry):
        await arq_app.fix_job({"deps": deps, "job_try": 79}, str(jid))
    async with session_factory() as s:
        assert (await s.get(FixJob, jid)).state == JobState.QUEUED
    # Last try: cancelled, group reopened.
    out = await arq_app.fix_job({"deps": deps, "job_try": 80}, str(jid))
    assert out == "CANCELLED"
    async with session_factory() as s:
        job = await s.get(FixJob, jid)
        assert job.state == JobState.CANCELLED
        assert job.failure_reason == "project busy: deferred too long"
        assert job.finished_at is not None
        assert (await s.get(ErrorGroup, gid)).status == GroupStatus.open
