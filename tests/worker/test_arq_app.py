import uuid

import pytest
from arq import Retry

from emend.db.models import JobState
from emend.worker import arq_app
from emend.worker.job import Deferred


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
    from emend.db.models import ErrorGroup, FixJob, GroupStatus, Project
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
    from emend.db.models import ErrorGroup, FixJob, GroupStatus, Project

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
    from emend.db.models import ErrorGroup, FixJob, GroupStatus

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
    from emend.db.models import ErrorGroup, FixJob, GroupStatus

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


@pytest.mark.parametrize("related,mode,ready,warning,impact", [
    (related, mode, ready, related != "off" and (mode != "function" or not ready), "off")
    for related in ("off", "usage", "deps", "class", "usage,deps", "class,deps",
                    "usage,deps,class")
    for mode, ready in (("window", False), ("function", False), ("function", True))
] + [("off", "window", False, False, "on")])
async def test_on_startup_wires_configured_provider(
    monkeypatch, tmp_path, caplog, related, mode, ready, warning, impact
):
    from cryptography.fernet import Fernet

    from emend.config import Settings
    from emend.github_app.provider import ConfiguredGitHubProvider

    settings = Settings(
        _env_file=None,
        secrets_key=Fernet.generate_key().decode(),
        jwt_secret="j" * 40,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/w.db",
        allowed_github_org="test-org",
        admin_github_logins=["admin"],
        llm_model="anthropic:claude-sonnet-4-5",
        public_base_url="http://localhost:8000",
        workspace_root=tmp_path / "ws",
    )
    monkeypatch.setattr(arq_app, "get_settings", lambda: settings)
    monkeypatch.setattr(arq_app, "RELATED_CONTEXT", related)
    monkeypatch.setattr(arq_app, "IMPACT_NOTE", impact)
    monkeypatch.setattr(arq_app, "IMPACT_NOTE_TIMEOUT_S", 45.5)
    monkeypatch.setattr(arq_app, "CONTEXT_MODE", mode)
    if ready:
        class Analyzer:
            supported_languages = ("python",)

        monkeypatch.setattr(arq_app, "_build_function_analyzer", Analyzer)
    elif mode == "function":
        def unavailable():
            raise RuntimeError("grammar missing")

        monkeypatch.setattr(arq_app, "_build_function_analyzer", unavailable)
    caplog.set_level("INFO", logger="emend.worker.arq_app")
    ctx = {"redis": object()}
    await arq_app.on_startup(ctx)
    try:
        provider = ctx["deps"].provider
        assert isinstance(provider, ConfiguredGitHubProvider)
        assert provider._http is ctx["http"]
        expected = ",".join(sorted(related.split(",")))
        config_logs = [
            record.message
            for record in caplog.records
            if record.message.startswith("worker config ")
        ]
        assert config_logs == [
            f"worker config context_mode={'function' if ready else 'window'} "
            f"related_context={expected} impact_note={impact} impact_timeout_s=45.5 "
            f"function_analyzer={'ready' if ready else 'unavailable'} "
            f"function_languages={'python' if ready else 'none'}"
        ]
        assert not any(".py" in message or "=" not in message for message in config_logs)
        related_warnings = [record.message for record in caplog.records
                            if record.message.startswith("related layers ")]
        assert len(related_warnings) == int(warning)
        if warning:
            assert "need CONTEXT_MODE=function and a loaded function analyzer" in related_warnings[0]
    finally:
        await arq_app.on_shutdown(ctx)
    assert ctx["http"].is_closed


async def test_job_fails_when_github_app_not_configured(session_factory, settings, tmp_path):
    from emend.db.models import ErrorGroup, FixJob
    from emend.github_app.provider import ConfiguredGitHubProvider
    from emend.worker.job import InMemoryLocker, WorkerDeps

    import httpx

    jid, gid = await _seed_job(session_factory, JobState.QUEUED)
    unconfigured = settings.model_copy(
        update={
            "github_app_id": None,
            "github_app_private_key": None,
            "github_oauth_client_id": None,
            "github_oauth_client_secret": None,
        }
    )
    async with httpx.AsyncClient() as http:
        deps = WorkerDeps(
            session_factory=session_factory,
            provider=ConfiguredGitHubProvider(session_factory, unconfigured, http),
            llm=None,
            locker=InMemoryLocker(),
            workspace_root=tmp_path / "ws",
        )
        out = await arq_app.fix_job({"deps": deps, "job_try": 1}, str(jid))
    assert out == JobState.FAILED.value
    async with session_factory() as s:
        job = await s.get(FixJob, jid)
        assert job.state == JobState.FAILED
        assert "github app not configured" in job.failure_reason


async def test_job_fails_cleanly_when_stored_app_config_undecryptable(
    session_factory, settings, tmp_path
):
    import httpx
    from cryptography.fernet import Fernet

    from emend.db.models import FixJob
    from emend.github_app.config import AppConfig, save_app_config
    from emend.github_app.provider import ConfiguredGitHubProvider
    from emend.secrets import SecretBox
    from emend.worker.job import InMemoryLocker, WorkerDeps

    jid, _ = await _seed_job(session_factory, JobState.QUEUED)
    async with session_factory() as s:
        await save_app_config(
            s,
            SecretBox(Fernet.generate_key().decode()),
            AppConfig(
                app_id=9, slug="hc", owner_login="o", client_id="c",
                client_secret="s", private_key_pem="pem",
            ),
            "whsec",
        )
    async with httpx.AsyncClient() as http:
        deps = WorkerDeps(
            session_factory=session_factory,
            provider=ConfiguredGitHubProvider(session_factory, settings, http),
            llm=None,
            locker=InMemoryLocker(),
            workspace_root=tmp_path / "ws",
        )
        out = await arq_app.fix_job({"deps": deps, "job_try": 1}, str(jid))
    assert out == JobState.FAILED.value
    async with session_factory() as s:
        job = await s.get(FixJob, jid)
        assert job.failure_reason == "github app config cannot be decrypted; check SECRETS_KEY"


async def test_fix_job_maps_deferred_delay_to_retry(monkeypatch):
    async def fake_run(job_id, deps):
        raise Deferred(
            "llm", delay_s=45, reason="LLM unavailable: deferred too long (rate limited)"
        )

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    with pytest.raises(Retry) as ei:
        await arq_app.fix_job({"deps": None}, str(uuid.uuid4()))
    assert ei.value.defer_score == 45 * 1000


async def test_last_try_llm_deferral_gives_up_with_llm_reason(monkeypatch, session_factory):
    from types import SimpleNamespace

    from emend.db.models import ErrorGroup, FixJob, GroupStatus

    jid, gid = await _seed_job(session_factory, JobState.QUEUED)

    async def fake_run(job_id, deps):
        raise Deferred(
            "llm", delay_s=60, reason="LLM unavailable: deferred too long (rate limited)"
        )

    monkeypatch.setattr(arq_app, "run_fix_job", fake_run)
    deps = SimpleNamespace(session_factory=session_factory)
    out = await arq_app.fix_job({"deps": deps, "job_try": 80}, str(jid))
    assert out == "CANCELLED"
    async with session_factory() as s:
        job = await s.get(FixJob, jid)
        assert job.state == JobState.CANCELLED
        assert job.failure_reason == "LLM unavailable: deferred too long (rate limited)"
        assert (await s.get(ErrorGroup, gid)).status == GroupStatus.open


async def test_on_startup_passes_llm_timeout_and_context_size(monkeypatch, tmp_path):
    from cryptography.fernet import Fernet

    from emend.config import Settings

    settings = Settings(
        _env_file=None,
        secrets_key=Fernet.generate_key().decode(),
        jwt_secret="j" * 40,
        database_url=f"sqlite+aiosqlite:///{tmp_path}/w2.db",
        allowed_github_org="test-org",
        admin_github_logins=["admin"],
        llm_model="anthropic:claude-sonnet-4-5",
        public_base_url="http://localhost:8000",
        workspace_root=tmp_path / "ws",
        llm_timeout_s=77,
        llm_max_context_chars=12_345,
    )
    monkeypatch.setattr(arq_app, "get_settings", lambda: settings)
    ctx = {"redis": object()}
    await arq_app.on_startup(ctx)
    try:
        assert ctx["deps"].llm._timeout_s == 77
        assert ctx["deps"].max_context_chars == 12_345
    finally:
        await arq_app.on_shutdown(ctx)
