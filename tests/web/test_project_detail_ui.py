from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from healcode.db.models import ErrorGroup, FixJob, GroupStatus, JobState, Project
from healcode.ingest.service import hash_ingest_key

MISSING = "00000000-0000-0000-0000-000000000000"


def _login(ctx, token=None):
    ctx.client.cookies.set(ctx.cookie, token or ctx.admin_session)


async def _group(session_factory, pid, title="Boom", status=GroupStatus.open, ext="g1", **kw):
    async with session_factory() as s:
        g = ErrorGroup(project_id=pid, source="generic", external_id=ext, title=title, status=status, **kw)
        s.add(g)
        await s.commit()
        return g.id


def _settings(ctx, **over):
    data = {
        "csrf_token": ctx.admin_csrf,
        "base_branch": "develop",
        "mode": "branch_only",
        "path_mappings": "/app/src => src\n\n  /srv => lib  ",
        "max_jobs_per_day": "5",
        "cooldown_hours": "",
        "max_attempts": "",
        "max_files": "",
        "max_diff_lines": "",
    }
    data.update(over)
    return data


def _action(ctx, gid, action, csrf=None):
    return ctx.client.post(
        f"/app/projects/{ctx.pid}/errors/{gid}/{action}",
        headers={"X-CSRF-Token": csrf or ctx.admin_csrf},
    )


async def test_project_detail_shows_errors_and_jobs(ctx, session_factory):
    gid = await _group(session_factory, ctx.pid, title="ZeroDivisionError here")
    async with session_factory() as s:
        job = FixJob(group_id=gid, project_id=ctx.pid, state=JobState.NEEDS_HUMAN)
        s.add(job)
        await s.commit()
        jid = job.id
    _login(ctx)
    r = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert r.status_code == 200
    assert "ZeroDivisionError here" in r.text
    assert f"/app/jobs/{jid}" in r.text and "NEEDS_HUMAN" in r.text
    assert f"/ingest/generic/{ctx.pid}" in r.text
    assert f'hx-post="/app/projects/{ctx.pid}/errors/{gid}/fix"' in r.text
    assert 'hx-swap="outerHTML"' in r.text
    assert "seed-key" not in r.text and "ingest_key_hash" not in r.text
    assert "<script>" not in r.text


async def test_detail_404_and_pagination(ctx, session_factory):
    _login(ctx)
    assert (await ctx.client.get(f"/app/projects/{MISSING}")).status_code == 404
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    async with session_factory() as s:
        for i in range(55):
            s.add(
                ErrorGroup(
                    project_id=ctx.pid,
                    source="generic",
                    external_id=f"e{i}",
                    title=f"T{i:02d}x",
                    last_seen=base + timedelta(minutes=i),
                )
            )
        await s.commit()
    r1 = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert "T54x" in r1.text and "T05x" in r1.text and "T04x" not in r1.text
    assert "?page=2" in r1.text
    r2 = await ctx.client.get(f"/app/projects/{ctx.pid}?page=2")
    assert "T04x" in r2.text and "T00x" in r2.text and "T05x" not in r2.text
    r3 = await ctx.client.get(f"/app/projects/{ctx.pid}?page=junk")
    assert r3.status_code == 200 and "T54x" in r3.text


async def test_error_title_is_escaped(ctx, session_factory):
    await _group(session_factory, ctx.pid, title="<script>alert(1)</script>")
    _login(ctx)
    r = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.text


async def test_settings_update_and_validation_errors(ctx, session_factory):
    _login(ctx)
    r = await ctx.client.post(f"/app/projects/{ctx.pid}/settings", data=_settings(ctx))
    assert r.status_code == 200
    async with session_factory() as s:
        p = await s.get(Project, ctx.pid)
        assert p.base_branch == "develop" and p.mode.value == "branch_only"
        assert p.path_mappings == [{"from": "/app/src", "to": "src"}, {"from": "/srv", "to": "lib"}]
        assert p.guardrails == {"max_jobs_per_day": 5}
    page = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert "/app/src =&gt; src" in page.text and "/srv =&gt; lib" in page.text
    bad = (
        {"base_branch": "has space"},
        {"path_mappings": "no arrow here"},
        {"max_files": "abc"},
        {"max_files": "0"},
        {"mode": "weird"},
    )
    for over in bad:
        r = await ctx.client.post(f"/app/projects/{ctx.pid}/settings", data=_settings(ctx, **over))
        assert r.status_code == 422, over
        assert 'class="field-error"' in r.text, over
    r = await ctx.client.post(
        f"/app/projects/{ctx.pid}/settings", data=_settings(ctx, path_mappings="no arrow here")
    )
    assert "no arrow here" in r.text
    async with session_factory() as s:
        assert (await s.get(Project, ctx.pid)).base_branch == "develop"


async def test_member_cannot_update_settings(ctx):
    _login(ctx, ctx.member_session)
    r = await ctx.client.post(
        f"/app/projects/{ctx.pid}/settings", data=_settings(ctx, csrf_token=ctx.member_csrf)
    )
    assert r.status_code == 403
    r = await ctx.client.post(
        f"/app/projects/{ctx.pid}/rotate-key", data={"csrf_token": ctx.member_csrf}
    )
    assert r.status_code == 403
    page = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert page.status_code == 200
    assert "rotate-key" not in page.text and 'name="base_branch"' not in page.text


async def test_settings_require_csrf(ctx):
    _login(ctx)
    r = await ctx.client.post(f"/app/projects/{ctx.pid}/settings", data=_settings(ctx, csrf_token="x"))
    assert r.status_code == 403


async def test_rotate_key_shows_new_key_once(ctx, session_factory):
    _login(ctx)
    page = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert "hx-confirm" in page.text
    r = await ctx.client.post(
        f"/app/projects/{ctx.pid}/rotate-key", data={"csrf_token": ctx.admin_csrf}
    )
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    key = r.text.split("Authorization: Bearer ", 1)[1].split('"', 1)[0].strip()
    assert len(key) >= 20
    again = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert key not in again.text
    async with session_factory() as s:
        assert (await s.get(Project, ctx.pid)).ingest_key_hash == hash_ingest_key(key)


async def test_fix_now_enqueues_and_row_updates(ctx, session_factory):
    gid = await _group(session_factory, ctx.pid)
    _login(ctx, ctx.member_session)
    r = await _action(ctx, gid, "fix", csrf=ctx.member_csrf)
    assert r.status_code == 200
    assert f'id="group-{gid}"' in r.text and "fixing" in r.text
    assert "<html" not in r.text
    async with session_factory() as s:
        jobs = (await s.execute(select(FixJob).where(FixJob.group_id == gid))).scalars().all()
        assert len(jobs) == 1 and jobs[0].state == JobState.QUEUED


async def test_fix_now_conflict_message(ctx, session_factory):
    gid = await _group(session_factory, ctx.pid, status=GroupStatus.pr_open)
    _login(ctx)
    r = await _action(ctx, gid, "fix")
    assert r.status_code == 200 and 'role="alert"' in r.text and f'id="group-{gid}"' in r.text
    gid2 = await _group(session_factory, ctx.pid, ext="g2")
    async with session_factory() as s:
        s.add(FixJob(group_id=gid2, project_id=ctx.pid, state=JobState.QUEUED))
        await s.commit()
    r = await _action(ctx, gid2, "fix")
    assert r.status_code == 200 and 'role="alert"' in r.text


async def test_fix_enqueue_failure_message(ctx, session_factory):
    async def boom(job_id):
        raise RuntimeError("down")

    ctx.app.state.enqueue = boom
    gid = await _group(session_factory, ctx.pid)
    _login(ctx)
    r = await _action(ctx, gid, "fix")
    assert r.status_code == 200
    assert "the queue is temporarily unavailable" in r.text and "down" not in r.text


async def test_ignore_and_reopen_buttons(ctx, session_factory):
    gid = await _group(session_factory, ctx.pid)
    _login(ctx)
    r = await _action(ctx, gid, "ignore")
    assert r.status_code == 200 and "ignored" in r.text and "/reopen" in r.text
    r = await _action(ctx, gid, "ignore")
    assert r.status_code == 200 and 'role="alert"' in r.text
    r = await _action(ctx, gid, "reopen")
    assert r.status_code == 200 and "/ignore" in r.text and "/fix" in r.text
    async with session_factory() as s:
        assert (await s.get(ErrorGroup, gid)).status == GroupStatus.open


async def test_action_errors(ctx, session_factory):
    gid = await _group(session_factory, ctx.pid)
    _login(ctx)
    assert (await _action(ctx, gid, "explode")).status_code == 404
    assert (await _action(ctx, MISSING, "ignore")).status_code == 404
    r = await ctx.client.post(f"/app/projects/{ctx.pid}/errors/{gid}/ignore")
    assert r.status_code == 403
