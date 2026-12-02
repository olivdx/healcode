from types import SimpleNamespace

from sqlalchemy import select

from healcode.db.models import (
    ErrorGroup,
    FixJob,
    GitHubInstallation,
    GroupStatus,
    JobAttempt,
    JobState,
)
from healcode.gitops.provider import ProviderError

MISSING = "00000000-0000-0000-0000-000000000000"
HX = {"HX-Request": "true"}


def _login(ctx, token=None):
    ctx.client.cookies.set(ctx.cookie, token or ctx.admin_session)


async def _job(session_factory, pid, state=JobState.NEEDS_HUMAN, ext="g1", gstatus=GroupStatus.open, **kw):
    async with session_factory() as s:
        g = ErrorGroup(project_id=pid, source="generic", external_id=ext, title="Boom", status=gstatus)
        s.add(g)
        await s.flush()
        j = FixJob(group_id=g.id, project_id=pid, state=state, **kw)
        s.add(j)
        await s.commit()
        return j.id, g.id


def _post(ctx, path, csrf=None, headers=None):
    return ctx.client.post(
        path, headers={"X-CSRF-Token": csrf or ctx.admin_csrf, **(headers or {})}
    )


async def test_job_detail_shows_attempts(ctx, session_factory):
    jid, _ = await _job(
        session_factory,
        ctx.pid,
        branch="healcode/fix-1",
        base_sha="abc123def",
        failure_reason="tests failed",
        pr_url="https://github.com/o/r/pull/3",
    )
    async with session_factory() as s:
        s.add(
            JobAttempt(
                job_id=jid,
                n=1,
                proposal={"root_cause": "division by zero", "summary": "guard divisor", "edits": []},
                patch_diff="--- a/x.py\n+++ b/x.py\n+if d:",
                error="pytest exploded",
            )
        )
        await s.commit()
    _login(ctx, ctx.member_session)
    r = await ctx.client.get(f"/app/jobs/{jid}")
    assert r.status_code == 200
    for text in (
        "NEEDS_HUMAN",
        "healcode/fix-1",
        "abc123def",
        "tests failed",
        "division by zero",
        "guard divisor",
        "+if d:",
        "pytest exploded",
    ):
        assert text in r.text
    assert (await ctx.client.get(f"/app/jobs/{MISSING}")).status_code == 404
    ctx.client.cookies.clear()
    assert (await ctx.client.get(f"/app/jobs/{jid}")).status_code == 303


async def test_diff_is_escaped(ctx, session_factory):
    jid, _ = await _job(session_factory, ctx.pid, failure_reason="<script>fr()</script>")
    async with session_factory() as s:
        s.add(
            JobAttempt(
                job_id=jid,
                n=1,
                proposal={"root_cause": "<script>rc()</script>", "summary": "<script>sm()</script>"},
                patch_diff="+<script>alert(1)</script>",
                error="<script>er()</script>",
            )
        )
        await s.commit()
    _login(ctx)
    r = await ctx.client.get(f"/app/jobs/{jid}")
    assert "<script>" not in r.text
    assert "&lt;script&gt;alert(1)" in r.text
    assert "&lt;script&gt;rc()" in r.text


async def test_pr_link_only_for_github_urls(ctx, session_factory):
    good, _ = await _job(session_factory, ctx.pid, ext="a", pr_url="https://github.com/o/r/pull/3")
    bad, _ = await _job(session_factory, ctx.pid, ext="b", pr_url="https://github.com.evil/x")
    js, _ = await _job(session_factory, ctx.pid, ext="c", pr_url="javascript:alert(1)")
    _login(ctx)
    assert 'href="https://github.com/o/r/pull/3"' in (await ctx.client.get(f"/app/jobs/{good}")).text
    for jid in (bad, js):
        r = await ctx.client.get(f"/app/jobs/{jid}")
        assert 'href="https://github.com.evil' not in r.text and "javascript:" not in r.text


async def test_retry_and_cancel_buttons(ctx, session_factory):
    queued, _ = await _job(session_factory, ctx.pid, JobState.QUEUED, ext="q", gstatus=GroupStatus.fixing)
    failed, fgid = await _job(session_factory, ctx.pid, JobState.FAILED, ext="f")
    _login(ctx)
    r = await ctx.client.get(f"/app/jobs/{queued}")
    assert f'hx-post="/app/jobs/{queued}/cancel"' in r.text and "/retry" not in r.text
    r = await ctx.client.get(f"/app/jobs/{failed}")
    assert f'hx-post="/app/jobs/{failed}/retry"' in r.text and "/cancel" not in r.text

    # CSRF required
    assert (await ctx.client.post(f"/app/jobs/{queued}/cancel")).status_code == 403
    assert (await _post(ctx, f"/app/jobs/{queued}/cancel", csrf="bad")).status_code == 403

    # cancel queued (HTMX) -> HX-Redirect, state changed
    r = await _post(ctx, f"/app/jobs/{queued}/cancel", headers=HX)
    assert r.status_code == 200 and r.headers["HX-Redirect"] == f"/app/jobs/{queued}"
    async with session_factory() as s:
        assert (await s.get(FixJob, queued)).state == JobState.CANCELLED

    # retry failed -> new job
    r = await _post(ctx, f"/app/jobs/{failed}/retry", headers=HX)
    assert r.status_code == 200
    async with session_factory() as s:
        jobs = (
            await s.execute(select(FixJob).where(FixJob.group_id == fgid, FixJob.id != failed))
        ).scalars().all()
        assert len(jobs) == 1
    assert r.headers["HX-Redirect"] == f"/app/jobs/{jobs[0].id}"
    # non-HTMX retry while active -> full 409 page; HTMX -> 200 inline alert
    r = await _post(ctx, f"/app/jobs/{failed}/retry")
    assert r.status_code == 409 and "<html" in r.text
    r = await _post(ctx, f"/app/jobs/{failed}/retry", headers=HX)
    assert r.status_code == 200 and 'role="alert"' in r.text and "<html" not in r.text
    assert (await _post(ctx, f"/app/jobs/{MISSING}/retry")).status_code == 404


async def test_cancel_conflict_htmx_vs_full_page(ctx, session_factory):
    running, _ = await _job(session_factory, ctx.pid, JobState.ANALYZING)
    _login(ctx)
    r = await _post(ctx, f"/app/jobs/{running}/cancel", headers=HX)
    assert r.status_code == 200 and 'role="alert"' in r.text and "<html" not in r.text
    r = await _post(ctx, f"/app/jobs/{running}/cancel")
    assert r.status_code == 409 and "<html" in r.text
    # CSRF failure via HTMX also yields inline feedback
    r = await _post(ctx, f"/app/jobs/{running}/cancel", csrf="bad", headers=HX)
    assert r.status_code == 200 and 'role="alert"' in r.text
    # member allowed
    _login(ctx, ctx.member_session)
    r = await _post(ctx, f"/app/jobs/{running}/cancel", csrf=ctx.member_csrf)
    assert r.status_code == 409


async def test_status_partial_polls_only_when_active(ctx, session_factory):
    active, _ = await _job(session_factory, ctx.pid, JobState.PATCHING, ext="a")
    done, _ = await _job(session_factory, ctx.pid, JobState.FAILED, ext="d")
    _login(ctx)
    r = await ctx.client.get(f"/app/jobs/{active}/status")
    assert r.status_code == 200 and "<html" not in r.text
    assert f'hx-get="/app/jobs/{active}/status"' in r.text
    assert 'hx-trigger="every 5s"' in r.text and 'hx-swap="outerHTML"' in r.text
    r = await ctx.client.get(f"/app/jobs/{done}/status")
    assert r.status_code == 200 and "hx-trigger" not in r.text and "hx-get" not in r.text
    assert "hx-trigger" in (await ctx.client.get(f"/app/jobs/{active}")).text
    assert (await ctx.client.get(f"/app/jobs/{MISSING}/status")).status_code == 404


class FakeGitHub:
    def __init__(self, fail=False):
        self.fail = fail
        self.app_config = SimpleNamespace(
            app_id=4242,
            slug="healcode-test",
            owner_login="test-org",
            client_id="Iv1.public",
            client_secret="SUPER-CLIENT-SECRET",
            private_key_pem="-----BEGIN PRIVATE KEY-----ZZZ",
        )

    async def ensure_config(self):
        return self.app_config

    async def list_installations(self):
        if self.fail:
            raise ProviderError(500, "boom")
        return [{"id": 11, "account": {"login": "test-org", "type": "Organization"}}]


async def test_github_page_admin_only_and_hides_secrets(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    async with session_factory() as s:
        s.add(GitHubInstallation(id=5, account_login="test-org", account_type="Organization", suspended=False))
        await s.commit()
    ctx.client.cookies.clear()
    assert (await ctx.client.get("/app/github")).status_code == 303
    _login(ctx, ctx.member_session)
    assert (await ctx.client.get("/app/github")).status_code == 403
    _login(ctx)
    r = await ctx.client.get("/app/github")
    assert r.status_code == 200
    assert "healcode-test" in r.text and "test-org" in r.text and "4242" in r.text
    assert 'href="https://github.com/apps/healcode-test/installations/new"' in r.text
    assert 'hx-post="/app/github/sync"' in r.text
    assert "SUPER-CLIENT-SECRET" not in r.text and "PRIVATE KEY" not in r.text


async def test_github_page_hides_install_link_for_bad_slug(ctx):
    fake = FakeGitHub()
    fake.app_config.slug = 'x"><script>'
    ctx.app.state.github = fake
    _login(ctx)
    r = await ctx.client.get("/app/github")
    assert "installations/new" not in r.text and "<script>" not in r.text


async def test_github_sync_route(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    async with session_factory() as s:
        s.add(GitHubInstallation(id=5, account_login="old", account_type="User", suspended=False))
        await s.commit()
    _login(ctx, ctx.member_session)
    assert (await _post(ctx, "/app/github/sync", csrf=ctx.member_csrf)).status_code == 403
    _login(ctx)
    assert (await ctx.client.post("/app/github/sync")).status_code == 403
    r = await _post(ctx, "/app/github/sync", headers=HX)
    assert r.status_code == 200 and "<html" not in r.text
    assert "test-org" in r.text and "suspended" in r.text
    ctx.app.state.github = FakeGitHub(fail=True)
    r = await _post(ctx, "/app/github/sync", headers=HX)
    assert r.status_code == 200 and 'role="alert"' in r.text
    assert (await _post(ctx, "/app/github/sync")).status_code == 502


async def test_htmx_errors_retarget_flash_region(ctx, session_factory):
    ctx.app.state.github = FakeGitHub(fail=True)
    _login(ctx)
    gid_job, gid = await _job(session_factory, ctx.pid, JobState.FAILED, ext="r")
    paths = [
        "/app/github/sync",
        f"/app/projects/{ctx.pid}/errors/{gid}/fix",
        f"/app/projects/{ctx.pid}/rotate-key",
    ]
    for path in paths:
        for csrf in (ctx.admin_csrf, "bad"):
            r = await _post(ctx, path, csrf=csrf, headers=HX)
            if r.status_code != 200 or 'role="alert"' not in r.text:
                continue
            assert r.headers["HX-Retarget"] == "#flash" and r.headers["HX-Reswap"] == "innerHTML"
    r = await _post(ctx, "/app/github/sync", headers=HX)
    assert r.headers["HX-Retarget"] == "#flash"
    r = await _post(ctx, f"/app/projects/{ctx.pid}/rotate-key", csrf="bad", headers=HX)
    assert r.status_code == 200 and r.headers["HX-Retarget"] == "#flash"
    r = await _post(ctx, f"/app/projects/{ctx.pid}/errors/{MISSING}/fix", headers=HX)
    assert r.headers["HX-Retarget"] == "#flash"
    assert 'id="flash"' in (await ctx.client.get("/app")).text


async def test_github_page_shows_client_id_only_public(ctx):
    ctx.app.state.github = FakeGitHub()
    _login(ctx)
    r = await ctx.client.get("/app/github")
    assert "Iv1.public" in r.text and "SUPER-CLIENT-SECRET" not in r.text


async def test_htmx_expired_session_redirects(ctx, session_factory):
    jid, _ = await _job(session_factory, ctx.pid, JobState.PATCHING)
    ctx.client.cookies.clear()
    r = await ctx.client.get(f"/app/jobs/{jid}/status", headers=HX)
    assert r.status_code == 200 and r.headers["HX-Redirect"] == "/app/login"
    assert (await ctx.client.get(f"/app/jobs/{jid}/status")).status_code == 303


async def test_retry_blocked_when_group_in_review(ctx, session_factory):
    jid, gid = await _job(session_factory, ctx.pid, JobState.FAILED, gstatus=GroupStatus.pr_open)
    _login(ctx)
    r = await ctx.client.get(f"/app/jobs/{jid}")
    assert "/retry" not in r.text
    assert (await _post(ctx, f"/app/jobs/{jid}/retry")).status_code == 409
    r = await _post(ctx, f"/app/jobs/{jid}/retry", headers=HX)
    assert r.status_code == 200 and 'role="alert"' in r.text
    r = await _post(ctx, f"/app/jobs/{jid}/retry", csrf="bad")
    assert r.status_code == 403
    async with session_factory() as s:
        n = len((await s.execute(select(FixJob).where(FixJob.group_id == gid))).scalars().all())
        assert n == 1


async def test_project_job_rows_pr_link_same_rule_as_job_status(ctx, session_factory):
    await _job(session_factory, ctx.pid, ext="a", pr_url="https://github.com/o/r/pull/3")
    await _job(session_factory, ctx.pid, ext="b", pr_url="https://evil.example/x")
    _login(ctx)
    r = await ctx.client.get(f"/app/projects/{ctx.pid}")
    assert r.status_code == 200
    assert 'href="https://github.com/o/r/pull/3"' in r.text
    assert "evil.example" not in r.text


async def test_retry_button_hidden_for_ignored_group_but_endpoint_allowed(ctx, session_factory):
    jid, gid = await _job(session_factory, ctx.pid, JobState.FAILED, ext="ig", gstatus=GroupStatus.ignored)
    _login(ctx)
    for path in (f"/app/jobs/{jid}", f"/app/jobs/{jid}/status"):
        r = await ctx.client.get(path)
        assert r.status_code == 200 and "/retry" not in r.text
    r = await _post(ctx, f"/app/jobs/{jid}/retry", headers=HX)
    assert r.status_code == 200 and "HX-Redirect" in r.headers
