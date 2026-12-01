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
    assert arq_app.WorkerSettings.job_timeout == arq_app.JOB_TIMEOUT_S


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


async def _seed_job(session_factory, state):
    from healcode.db.models import ErrorGroup, FixJob, GroupStatus, Project

    async with session_factory() as s:
        p = Project(name="p", github_installation_id=1, repo_full_name="o/r",
                    base_branch="main", ingest_key_hash="h")
        s.add(p)
        await s.flush()
        g = ErrorGroup(project_id=p.id, source="generic", external_id="f", title="t",
                       status=GroupStatus.fixing, event_count=1)
        s.add(g)
        await s.flush()
        j = FixJob(group_id=g.id, project_id=p.id, state=state)
        s.add(j)
        await s.commit()
        return j.id, g.id


def _deps(session_factory, tmp_path):
    from types import SimpleNamespace

    class Provider:
        def clone_url(self, repo):
            return (tmp_path / "no-such-remote.git").as_uri()

    return SimpleNamespace(
        session_factory=session_factory, provider=Provider(), workspace_root=tmp_path / "ws"
    )


async def test_rerun_after_worker_death_fails_interrupted_job(
    monkeypatch, session_factory, tmp_path
):
    from healcode.db.models import ErrorGroup, FixJob, GroupStatus

    jid, gid = await _seed_job(session_factory, JobState.PATCHING)

    async def fake_run(job_id, deps):
        raise AssertionError("must not run the pipeline for an interrupted job")

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    ctx = {"deps": _deps(session_factory, tmp_path), "job_try": 2}
    assert await arq_app.fix_job(ctx, str(jid)) == JobState.FAILED.value
    async with session_factory() as s:
        job = await s.get(FixJob, jid)
        assert job.state == JobState.FAILED
        assert job.failure_reason == "worker interrupted"
        assert job.finished_at is not None
        assert (await s.get(ErrorGroup, gid)).status == GroupStatus.open


async def test_first_try_with_active_job_is_untouched(session_factory, tmp_path):
    from healcode.db.models import ErrorGroup, FixJob, GroupStatus

    jid, gid = await _seed_job(session_factory, JobState.PATCHING)
    ctx = {"deps": _deps(session_factory, tmp_path), "job_try": 1}
    # Real run_fix_job: a non-QUEUED job is skipped as before.
    assert await arq_app.fix_job(ctx, str(jid)) == JobState.PATCHING.value
    async with session_factory() as s:
        job = await s.get(FixJob, jid)
        assert job.state == JobState.PATCHING
        assert job.failure_reason is None
        assert (await s.get(ErrorGroup, gid)).status == GroupStatus.fixing


async def test_rerun_of_queued_job_runs_normally(monkeypatch, session_factory, tmp_path):
    jid, _ = await _seed_job(session_factory, JobState.QUEUED)
    seen = []

    async def fake_run(job_id, deps):
        seen.append(job_id)
        return JobState.PR_OPENED

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    ctx = {"deps": _deps(session_factory, tmp_path), "job_try": 5}
    assert await arq_app.fix_job(ctx, str(jid)) == JobState.PR_OPENED.value
    assert seen == [jid]
