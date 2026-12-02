import html
import json
import re

import httpx
import jwt as pyjwt
import pytest_asyncio
import respx
from sqlalchemy import select, text

from healcode.api.app import create_app
from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import issue_session_token
from healcode.web.csrf import csrf_token_for
from healcode.db.models import GitHubInstallation, Role, User
from healcode.github_app.manifest import build_manifest
from healcode.gitops.provider import ProviderError

SETUP_TOKEN = "s" * 40
API = "https://api.github.com"


def _unconfigured(settings, **extra):
    return settings.model_copy(
        update={
            "github_app_id": None,
            "github_app_private_key": None,
            "github_oauth_client_id": None,
            "github_oauth_client_secret": None,
            "setup_token": SETUP_TOKEN,
            **extra,
        }
    )


async def _noop_enqueue(job_id):
    return None


class FakeGitHub:
    def __init__(self):
        self.installations = {}
        self.listed = []
        self.invalidated = 0
        self.fail = False

    def invalidate(self):
        self.invalidated += 1

    async def get_installation(self, installation_id):
        if self.fail or installation_id not in self.installations:
            raise ProviderError(404, "not found")
        return self.installations[installation_id]

    async def list_installations(self):
        return self.listed

    async def list_installation_repos(self, installation_id):
        if self.fail:
            raise ProviderError(500, "boom")
        return ["test-org/a", "test-org/b"]

    async def list_branches(self, installation_id, repo):
        if self.fail:
            raise ProviderError(500, "boom")
        return ["main", "dev"]


def _inst(id_, login="test-org", suspended_at=None, type_="Organization"):
    return {
        "id": id_,
        "account": {"login": login, "type": type_},
        "suspended_at": suspended_at,
    }


@pytest_asyncio.fixture
async def ctx(session_factory, settings):
    app = create_app(
        _unconfigured(settings), session_factory=session_factory, enqueue=_noop_enqueue
    )
    fake = FakeGitHub()
    app.state.github = fake
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield client, app, fake


async def _login(client, app, session_factory, role=Role.admin):
    async with session_factory() as s:
        u = User(github_user_id=1 if role == Role.admin else 2, login=role.value, role=role)
        s.add(u)
        await s.commit()
        uid = u.id
    client.cookies.set(SESSION_COOKIE, issue_session_token(uid, app.state.settings))


async def _setup_cookie(client):
    r = await client.post("/setup/token", data={"token": SETUP_TOKEN})
    assert r.status_code in (302, 303)
    return r


def _manifest_from(page: str) -> dict:
    m = re.search(r'name="manifest" value="([^"]*)"', page)
    assert m
    return json.loads(html.unescape(m.group(1)))


async def test_setup_404_without_setup_token_configured(session_factory, settings):
    app = create_app(
        _unconfigured(settings, setup_token=None),
        session_factory=session_factory,
        enqueue=_noop_enqueue,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/setup")).status_code == 404


async def test_setup_token_wrong_403(ctx):
    client, _, _ = ctx
    r = await client.post("/setup/token", data={"token": "nope"})
    assert r.status_code == 403
    assert "hc_setup" not in r.headers.get("set-cookie", "")
    assert "<html" in r.text and 'role="alert"' in r.text and 'name="token"' in r.text
    assert "application/json" not in r.headers["content-type"]


async def test_setup_shows_token_form_first(ctx):
    client, _, _ = ctx
    r = await client.get("/setup")
    assert r.status_code == 200
    assert 'name="token"' in r.text and 'name="manifest"' not in r.text


async def test_setup_token_sets_cookie_and_shows_manifest_form(ctx):
    client, _, _ = ctx
    r = await _setup_cookie(client)
    assert r.headers["location"] == "/setup"
    assert "httponly" in r.headers["set-cookie"].lower()
    page = await client.get("/setup")
    assert page.status_code == 200
    assert not re.search(r"<script(?![^>]*src=)", page.text)  # no inline script
    assert (
        'action="https://github.com/organizations/test-org/settings/apps/new?state='
        in page.text
    )
    assert "hc_setup_state" in page.headers["set-cookie"]
    state = client.cookies.get("hc_setup_state")
    assert f"state={state}" in page.text
    assert SETUP_TOKEN not in page.text


async def test_manifest_contains_exact_permissions_and_urls(ctx):
    client, app, _ = ctx
    await _setup_cookie(client)
    page = await client.get("/setup")
    manifest = _manifest_from(page.text)
    assert manifest == build_manifest(app.state.settings)
    assert manifest["default_permissions"] == {
        "contents": "write",
        "pull_requests": "write",
        "issues": "write",
        "metadata": "read",
        "members": "read",
    }
    assert manifest["public"] is False
    # GitHub rejects unreachable hook URLs (localhost) even when inactive.
    assert "hook_attributes" not in manifest
    assert manifest["redirect_url"] == "http://localhost:8000/setup/github/callback"
    assert manifest["callback_urls"] == ["http://localhost:8000/auth/github/callback"]
    assert manifest["setup_url"] == "http://localhost:8000/github/installed"
    assert manifest["setup_on_update"] is True
    assert manifest["name"] == "HealCode test-org"


def test_manifest_name_truncated(settings):
    s = settings.model_copy(update={"allowed_github_org": "o" * 60})
    assert len(build_manifest(s)["name"]) == 34


CONVERSION = {
    "id": 777,
    "slug": "healcode-test-org",
    "owner": {"login": "test-org"},
    "client_id": "Iv1.abc",
    "client_secret": "CLIENT-SECRET-VALUE",
    "pem": "-----BEGIN PRIVATE KEY-----\nPEM-SECRET\n-----END PRIVATE KEY-----",
    "webhook_secret": "WEBHOOK-SECRET-VALUE",
}


async def _start(client):
    await _setup_cookie(client)
    await client.get("/setup")
    return client.cookies.get("hc_setup_state")


async def test_callback_without_setup_cookie_403(ctx):
    client, _, _ = ctx
    r = await client.get("/setup/github/callback", params={"code": "abc", "state": "x"})
    assert r.status_code == 403


async def test_callback_state_mismatch_400(ctx):
    client, _, _ = ctx
    await _start(client)
    r = await client.get("/setup/github/callback", params={"code": "abc", "state": "wrong"})
    assert r.status_code == 400


async def test_callback_invalid_code_400(ctx):
    client, _, _ = ctx
    state = await _start(client)
    r = await client.get("/setup/github/callback", params={"code": "../x", "state": state})
    assert r.status_code == 400


@respx.mock
async def test_callback_conversion_failure_502_no_secret(ctx):
    client, _, fake = ctx
    state = await _start(client)
    respx.post(f"{API}/app-manifests/abc/conversions").respond(422, json={"message": "bad"})
    r = await client.get("/setup/github/callback", params={"code": "abc", "state": state})
    assert r.status_code == 502
    assert fake.invalidated == 0


@respx.mock
async def test_callback_saves_encrypted_config_and_redirects_to_install(ctx, session_factory):
    client, _, fake = ctx
    state = await _start(client)
    route = respx.post(f"{API}/app-manifests/abc/conversions").respond(201, json=CONVERSION)
    r = await client.get("/setup/github/callback", params={"code": "abc", "state": state})
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"] == "https://github.com/apps/healcode-test-org/installations/new"
    req = route.calls[0].request
    assert req.headers["x-github-api-version"] == "2022-11-28"
    assert req.headers["accept"] == "application/vnd.github+json"
    assert fake.invalidated == 1
    assert "hc_setup_state=" in r.headers["set-cookie"]
    async with session_factory() as s:
        row = (await s.execute(text("select * from github_app"))).mappings().one()
    blob = b"".join(bytes(v) for v in row.values() if isinstance(v, (bytes, memoryview)))
    for secret in (b"CLIENT-SECRET-VALUE", b"PEM-SECRET", b"WEBHOOK-SECRET-VALUE"):
        assert secret not in blob
    assert row["app_id"] == 777 and row["slug"] == "healcode-test-org"
    assert "CLIENT-SECRET-VALUE" not in r.text


@respx.mock
async def test_setup_disabled_once_configured(ctx):
    client, _, _ = ctx
    state = await _start(client)
    respx.post(f"{API}/app-manifests/abc/conversions").respond(201, json=CONVERSION)
    await client.get("/setup/github/callback", params={"code": "abc", "state": state})
    assert (await client.get("/setup")).status_code == 404
    assert (await client.post("/setup/token", data={"token": SETUP_TOKEN})).status_code == 404
    r = await client.get("/setup/github/callback", params={"code": "abc", "state": state})
    assert r.status_code == 404


async def test_setup_404_when_stored_config_undecryptable(ctx, session_factory):
    from cryptography.fernet import Fernet

    from healcode.github_app.config import AppConfig, save_app_config
    from healcode.secrets import SecretBox

    client, _, _ = ctx
    async with session_factory() as s:
        await save_app_config(
            s,
            SecretBox(Fernet.generate_key().decode()),
            AppConfig(1, "slug", "o", "cid", "cs", "pem"),
            None,
        )
    assert (await client.get("/setup")).status_code == 404


async def test_setup_404_when_env_configured(session_factory, settings):
    app = create_app(
        settings.model_copy(update={"setup_token": SETUP_TOKEN}),
        session_factory=session_factory,
        enqueue=_noop_enqueue,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.get("/setup")).status_code == 404


@respx.mock
async def test_callback_concurrent_save_conflict_409(ctx, session_factory, monkeypatch):
    from healcode.github_app import routes

    client, _, fake = ctx
    state = await _start(client)
    respx.post(f"{API}/app-manifests/abc/conversions").respond(201, json=CONVERSION)
    real = routes.save_app_config

    async def racing(session, box, cfg, webhook, **kw):
        # a concurrent callback wins right before our save
        async with session_factory() as other:
            await real(other, box, cfg, webhook)
        await real(session, box, cfg, webhook, **kw)

    monkeypatch.setattr(routes, "save_app_config", racing)
    r = await client.get("/setup/github/callback", params={"code": "abc", "state": state})
    assert r.status_code == 409
    assert fake.invalidated == 0


async def test_installed_requires_admin_or_setup_cookie(ctx, session_factory):
    client, app, fake = ctx
    fake.installations[5] = _inst(5)
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code == 401
    await _login(client, app, session_factory, Role.member)
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code == 403


async def test_installed_rejects_unverified_installation(ctx, session_factory):
    client, app, fake = ctx
    await _login(client, app, session_factory)
    r = await client.get("/github/installed", params={"installation_id": 999})
    assert r.status_code == 400
    fake.installations[6] = _inst(6, login="evil-org")
    r = await client.get("/github/installed", params={"installation_id": 6})
    assert r.status_code == 400
    async with session_factory() as s:
        assert (await s.execute(select(GitHubInstallation))).first() is None


async def test_installed_records_installation(ctx, session_factory):
    client, app, fake = ctx
    await _login(client, app, session_factory)
    fake.installations[5] = _inst(5, login="Test-Org", suspended_at="2026-01-01T00:00:00Z")
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"] == "/app/github"
    async with session_factory() as s:
        row = await s.get(GitHubInstallation, 5)
    assert row.account_login == "Test-Org" and row.suspended is True
    assert row.account_type == "Organization"


async def test_installed_with_setup_cookie_shows_done_page(ctx, session_factory):
    client, _, fake = ctx
    fake.installations[5] = _inst(5)
    await _setup_cookie(client)
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code == 200
    assert 'href="/app/login"' in r.text
    async with session_factory() as s:
        assert await s.get(GitHubInstallation, 5) is not None


async def test_installed_rejects_forged_setup_cookie(ctx):
    client, app, fake = ctx
    fake.installations[5] = _inst(5)
    secret = app.state.settings.jwt_secret
    wrong_purpose = pyjwt.encode({"purpose": "other", "exp": 9999999999}, secret, "HS256")
    client.cookies.set("hc_setup", wrong_purpose)
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code == 401
    expired = pyjwt.encode({"purpose": "setup", "exp": 1}, secret, "HS256")
    client.cookies.set("hc_setup", expired)
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code == 401


async def test_sync_marks_missing_installations_suspended(ctx, session_factory):
    client, app, fake = ctx
    await _login(client, app, session_factory)
    async with session_factory() as s:
        for i in (1, 2):
            s.add(
                GitHubInstallation(
                    id=i, account_login="test-org", account_type="Organization", suspended=False
                )
            )
        await s.commit()
    fake.listed = [_inst(2), _inst(3, suspended_at="2026-01-01T00:00:00Z")]
    csrf = csrf_token_for(client.cookies.get(SESSION_COOKIE), app.state.settings)
    r = await client.post("/github/installations/sync", headers={"X-CSRF-Token": csrf})
    assert r.status_code == 200
    by_id = {i["id"]: i for i in (await client.get("/github/installations")).json()}
    assert by_id[1]["suspended"] is True
    assert by_id[2]["suspended"] is False
    assert by_id[3]["suspended"] is True


async def test_repos_and_branches_admin_only(ctx, session_factory):
    client, app, fake = ctx
    for url in (
        "/github/installations",
        "/github/installations/1/repos",
        "/github/installations/1/repos/test-org/a/branches",
    ):
        assert (await client.get(url)).status_code == 401
    assert (await client.post("/github/installations/sync")).status_code == 401
    await _login(client, app, session_factory)
    assert (await client.get("/github/installations/1/repos")).json() == [
        "test-org/a",
        "test-org/b",
    ]
    r = await client.get("/github/installations/1/repos/test-org/a/branches")
    assert r.json() == ["main", "dev"]
    r = await client.get("/github/installations/1/repos/te st/a%20b/branches")
    assert r.status_code == 400
    fake.fail = True
    r = await client.get("/github/installations/1/repos")
    assert r.status_code == 502 and "boom" not in r.text


async def test_installed_unauthenticated_renders_html_with_login_link(ctx):
    client, _, _ = ctx
    r = await client.get("/github/installed", params={"installation_id": 5})
    assert r.status_code == 401 and "<html" in r.text
    assert 'href="/app/login"' in r.text and "Đồng bộ" in r.text


async def test_installed_without_installation_id_explains_owner_approval(ctx, session_factory):
    client, app, _ = ctx
    await _login(client, app, session_factory)
    r = await client.get("/github/installed", params={"setup_action": "request"})
    assert r.status_code == 400 and "<html" in r.text
    assert "setup_action=request" in r.text and "owner" in r.text
