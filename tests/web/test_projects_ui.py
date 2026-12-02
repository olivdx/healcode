from types import SimpleNamespace

from sqlalchemy import select

from healcode.db.models import ErrorGroup, FixJob, GitHubInstallation, GroupStatus, JobState, Project
from healcode.gitops.provider import ProviderError


class FakeGitHub:
    def __init__(self, repos=None, branches=None, fail=False):
        self.repos = repos if repos is not None else ["test-org/app", "test-org/other"]
        self.branches = branches if branches is not None else ["dev", "main"]
        self.fail = fail
        self.app_config = SimpleNamespace(
            slug="healcode-test", owner_login="test-org", app_id=4242, client_id="Iv1.public"
        )

    async def ensure_config(self):
        return self.app_config

    async def list_installation_repos(self, installation_id):
        if self.fail:
            raise ProviderError(500, "boom secret-detail")
        return self.repos

    async def list_branches(self, installation_id, repo):
        if self.fail:
            raise ProviderError(500, "boom secret-detail")
        return self.branches


def _login(ctx, token=None):
    ctx.client.cookies.set(ctx.cookie, token or ctx.admin_session)


async def _add_installations(session_factory):
    async with session_factory() as s:
        s.add_all(
            [
                GitHubInstallation(id=7, account_login="Test-Org", account_type="Organization", suspended=False),
                GitHubInstallation(id=8, account_login="test-org", account_type="Organization", suspended=True),
                GitHubInstallation(id=9, account_login="evil", account_type="User", suspended=False),
            ]
        )
        await s.commit()


def _form(ctx, **over):
    data = {
        "csrf_token": ctx.admin_csrf,
        "installation_id": "7",
        "repo": "test-org/app",
        "base_branch": "main",
        "name": "app",
        "mode": "pr",
    }
    data.update(over)
    return data


async def test_dashboard_lists_projects(ctx, session_factory):
    async with session_factory() as s:
        g1 = ErrorGroup(project_id=ctx.pid, source="generic", external_id="a", title="A")
        g2 = ErrorGroup(project_id=ctx.pid, source="generic", external_id="b", title="B")
        g3 = ErrorGroup(
            project_id=ctx.pid, source="generic", external_id="c", title="C", status=GroupStatus.ignored
        )
        s.add_all([g1, g2, g3])
        await s.flush()
        s.add(FixJob(group_id=g1.id, project_id=ctx.pid, state=JobState.NEEDS_HUMAN))
        await s.commit()
    _login(ctx)
    r = await ctx.client.get("/app")
    assert r.status_code == 200
    assert "o/r" in r.text and "main" in r.text and "NEEDS_HUMAN" in r.text
    assert "/app/projects/new" in r.text
    _login(ctx, ctx.member_session)
    r = await ctx.client.get("/app")
    assert "o/r" in r.text and "/app/projects/new" not in r.text


async def test_member_cannot_open_new_project_page(ctx):
    _login(ctx, ctx.member_session)
    assert (await ctx.client.get("/app/projects/new")).status_code == 403
    assert (await ctx.client.get("/app/partials/repos?installation_id=7")).status_code == 403


async def test_no_installation_shows_install_link(ctx):
    ctx.app.state.github = FakeGitHub()
    _login(ctx)
    r = await ctx.client.get("/app/projects/new")
    assert r.status_code == 200
    assert "https://github.com/apps/healcode-test/installations/new" in r.text


async def test_new_page_lists_only_allowed_installations(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.get("/app/projects/new")
    assert 'value="7"' in r.text
    assert 'value="8"' not in r.text and 'value="9"' not in r.text
    assert "hx-get" in r.text and "<script>" not in r.text


async def test_repo_partial_lists_installation_repos(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.get("/app/partials/repos?installation_id=7")
    assert r.status_code == 200
    assert "test-org/app" in r.text and "test-org/other" in r.text
    ctx.app.state.github = FakeGitHub(fail=True)
    r = await ctx.client.get("/app/partials/repos?installation_id=7")
    assert r.status_code == 200 and "secret-detail" not in r.text and "alert" in r.text
    r = await ctx.client.get("/app/partials/branches?installation_id=7&repo=bad repo")
    assert r.status_code == 200 and 'role="alert"' in r.text and "Repo không hợp lệ" in r.text


async def test_branch_partial_defaults_main(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.get("/app/partials/branches?installation_id=7&repo=test-org/app")
    assert r.status_code == 200
    assert 'value="main" selected' in r.text and 'value="dev" selected' not in r.text
    assert 'value="dev"' in r.text


async def test_create_project_shows_key_once(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.post("/app/projects", data=_form(ctx))
    assert r.status_code == 200
    assert "/ingest/generic/" in r.text and "<pre>" in r.text and "curl" in r.text
    async with session_factory() as s:
        p = (await s.execute(select(Project).where(Project.repo_full_name == "test-org/app"))).scalar_one()
    assert f"/app/projects/{p.id}" in r.text
    key = r.text.split("Authorization: Bearer ", 1)[1].split('"', 1)[0].strip()
    assert len(key) >= 20
    assert r.headers["cache-control"] == "no-store"
    again = await ctx.client.get(f"/app/projects/{p.id}")
    assert again.status_code == 200
    assert key not in again.text
    assert key not in (await ctx.client.get("/app")).text


async def test_create_project_rejects_repo_outside_installation(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    for over in (
        {"repo": "test-org/nope"},
        {"installation_id": "9"},
        {"installation_id": "8"},
        {"base_branch": "ghost"},
    ):
        r = await ctx.client.post("/app/projects", data=_form(ctx, **over))
        assert r.status_code == 400, over
        assert 'role="alert"' in r.text
    async with session_factory() as s:
        n = (await s.execute(select(Project).where(Project.repo_full_name.like("test-org/%")))).all()
    assert n == []


async def test_create_project_requires_csrf_and_admin(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.post("/app/projects", data=_form(ctx, csrf_token="bad"))
    assert r.status_code == 403
    _login(ctx, ctx.member_session)
    r = await ctx.client.post("/app/projects", data=_form(ctx))
    assert r.status_code == 403


async def test_create_project_blank_name_falls_back_to_repo(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.post("/app/projects", data=_form(ctx, name="   "))
    assert r.status_code == 200
    async with session_factory() as s:
        p = (await s.execute(select(Project).where(Project.repo_full_name == "test-org/app"))).scalar_one()
    assert p.name == "app"


async def test_installation_select_loads_repos_on_load(ctx, session_factory):
    ctx.app.state.github = FakeGitHub()
    await _add_installations(session_factory)
    _login(ctx)
    r = await ctx.client.get("/app/projects/new")
    assert 'hx-trigger="load, change"' in r.text
    r = await ctx.client.get("/app/partials/repos?installation_id=")
    assert r.status_code == 200 and 'role="alert"' not in r.text
