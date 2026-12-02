import uuid
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest_asyncio
import respx
from fastapi import Depends, FastAPI
from sqlalchemy import select

from healcode.auth.deps import current_user, require_admin
from healcode.auth.github_oauth import router
from healcode.auth.tokens import InvalidSession, decode_session_token, issue_session_token
from healcode.db.models import Role, User
from healcode.github_app.config import AppConfig, save_app_config
from healcode.secrets import SecretBox

TOKEN_URL = "https://github.com/login/oauth/access_token"


@pytest_asyncio.fixture
async def ctx(session_factory, settings):
    app = FastAPI()
    app.include_router(router)
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.secret_box = SecretBox(settings.secrets_key)

    @app.get("/me")
    async def me(user: User = Depends(current_user)):
        return {"login": user.login}

    @app.get("/admin")
    async def admin(user: User = Depends(require_admin)):
        return {"login": user.login}

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        yield client, app


def mock_github(login="alice", gh_id=42, membership="active", token="gho_x"):
    respx.post(TOKEN_URL).respond(json={"access_token": token})
    respx.get("https://api.github.com/user").respond(json={"id": gh_id, "login": login})
    respx.get("https://api.github.com/user/memberships/orgs/test-org").respond(
        json={"state": membership}
    )


async def start_login(client):
    r = await client.get("/auth/github/login")
    assert r.status_code in (302, 307)
    from urllib.parse import parse_qs, urlparse

    q = parse_qs(urlparse(r.headers["location"]).query)
    return q["state"][0], r


async def test_login_redirects_to_github(ctx):
    client, _ = ctx
    state, r = await start_login(client)
    loc = r.headers["location"]
    assert loc.startswith("https://github.com/login/oauth/authorize?")
    assert "client_id=test-client-id" in loc
    assert "scope=read%3Aorg" in loc or "scope=read:org" in loc
    assert "httponly" in r.headers["set-cookie"].lower()


async def test_callback_rejects_state_mismatch_400(ctx):
    client, _ = ctx
    await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": "wrong"})
    assert r.status_code == 400


@respx.mock
async def test_callback_rejects_non_member_403(ctx):
    client, _ = ctx
    mock_github(membership="pending")
    state, _ = await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
    assert r.status_code == 403
    assert "hc_session" not in r.headers.get("set-cookie", "")


@respx.mock
async def test_callback_github_error_401(ctx):
    client, _ = ctx
    respx.post(TOKEN_URL).respond(json={"error": "bad_verification_code"})
    state, _ = await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
    assert r.status_code == 401


@respx.mock
async def test_callback_member_sets_cookie_and_creates_member_user(ctx, session):
    client, _ = ctx
    mock_github()
    state, _ = await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/app"
    cookies = " ".join(r.headers.get_list("set-cookie")).lower()
    assert "hc_session=" in cookies and "httponly" in cookies and "samesite=lax" in cookies
    assert "secure" not in cookies  # http base url
    user = (await session.execute(select(User))).scalar_one()
    assert user.login == "alice" and user.role == Role.member
    assert (await client.get("/me")).json() == {"login": "alice"}


@respx.mock
async def test_callback_admin_login_gets_admin_role(ctx, session):
    client, _ = ctx
    mock_github(login="Admin", gh_id=7)
    state, _ = await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
    assert r.status_code in (302, 307)
    user = (await session.execute(select(User))).scalar_one()
    assert user.role == Role.admin
    assert (await client.get("/admin")).status_code == 200


@respx.mock
async def test_role_recomputed_on_relogin(ctx, session, settings):
    client, _ = ctx
    mock_github(login="Admin", gh_id=7)
    state, _ = await start_login(client)
    await client.get("/auth/github/callback", params={"code": "c", "state": state})
    settings.admin_github_logins = []
    respx.reset()
    mock_github(login="Admin", gh_id=7)
    state, _ = await start_login(client)
    await client.get("/auth/github/callback", params={"code": "c", "state": state})
    session.expire_all()
    user = (await session.execute(select(User))).scalar_one()
    assert user.role == Role.member


async def test_current_user_rejects_missing_401(ctx):
    client, _ = ctx
    assert (await client.get("/me")).status_code == 401


async def test_current_user_rejects_tampered_token_401(ctx, settings):
    client, _ = ctx
    tok = issue_session_token(uuid.uuid4(), settings)
    r = await client.get("/me", headers={"Authorization": f"Bearer {tok}x"})
    assert r.status_code == 401


async def test_current_user_rejects_expired_token_401(ctx, settings):
    client, _ = ctx
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    tok = jwt.encode(
        {"sub": str(uuid.uuid4()), "exp": past}, settings.jwt_secret, algorithm="HS256"
    )
    r = await client.get("/me", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


async def test_current_user_rejects_deleted_user_401(ctx, settings):
    client, _ = ctx
    tok = issue_session_token(uuid.uuid4(), settings)
    r = await client.get("/me", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 401


async def test_require_admin_forbids_member_403(ctx, session, settings):
    client, _ = ctx
    u = User(github_user_id=1, login="bob", role=Role.member)
    session.add(u)
    await session.commit()
    tok = issue_session_token(u.id, settings)
    r = await client.get("/admin", headers={"Authorization": f"Bearer {tok}"})
    assert r.status_code == 403


def test_token_roundtrip_and_invalid(settings):
    uid = uuid.uuid4()
    assert decode_session_token(issue_session_token(uid, settings), settings) == uid
    import pytest

    with pytest.raises(InvalidSession):
        decode_session_token("garbage", settings)
    no_exp = jwt.encode({"sub": str(uid)}, settings.jwt_secret, algorithm="HS256")
    with pytest.raises(InvalidSession):
        decode_session_token(no_exp, settings)


def _unconfigured(settings):
    return settings.model_copy(
        update={
            "github_app_id": None,
            "github_app_private_key": None,
            "github_oauth_client_id": None,
            "github_oauth_client_secret": None,
        }
    )


async def test_login_uses_db_app_client_id(ctx, session, settings):
    client, app = ctx
    app.state.settings = _unconfigured(settings)
    await save_app_config(
        session,
        app.state.secret_box,
        AppConfig(
            app_id=9,
            slug="hc",
            owner_login="test-org",
            client_id="db-client-id",
            client_secret="db-secret",
            private_key_pem="pem",
        ),
        "whsec",
    )
    _, r = await start_login(client)
    assert "client_id=db-client-id" in r.headers["location"]
    assert "scope=read%3Aorg" in r.headers["location"]


@respx.mock
async def test_callback_token_exchange_uses_db_client_credentials(ctx, session, settings):
    from urllib.parse import parse_qs

    client, app = ctx
    app.state.settings = _unconfigured(settings)
    await save_app_config(
        session,
        app.state.secret_box,
        AppConfig(
            app_id=9,
            slug="hc",
            owner_login="test-org",
            client_id="db-client-id",
            client_secret="db-secret",
            private_key_pem="pem",
        ),
        "whsec",
    )
    mock_github()
    state, _ = await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
    assert r.status_code in (302, 303, 307)
    sent = parse_qs(respx.calls[0].request.content.decode())
    assert sent["client_id"] == ["db-client-id"]
    assert sent["client_secret"] == ["db-secret"]
    assert sent["code"] == ["c"]


async def test_callback_denials_render_html_with_same_status(ctx):
    client, _ = ctx
    with respx.mock:
        mock_github(membership="pending")
        state, _ = await start_login(client)
        r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
        assert r.status_code == 403 and "<html" in r.text and "test-org" in r.text
    with respx.mock:
        respx.post(TOKEN_URL).respond(json={"error": "bad_verification_code"})
        state, _ = await start_login(client)
        r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
        assert r.status_code == 401 and "<html" in r.text


async def test_login_503_when_unconfigured(ctx, settings):
    client, app = ctx
    app.state.settings = _unconfigured(settings)
    r = await client.get("/auth/github/login")
    assert r.status_code == 503
    assert "/setup" in r.text
    assert "hc_oauth_state" not in r.headers.get("set-cookie", "")


async def test_callback_503_when_unconfigured(ctx, settings):
    client, app = ctx
    app.state.settings = _unconfigured(settings)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": "s"})
    assert r.status_code == 503


async def test_login_503_when_stored_config_undecryptable(ctx, session, settings):
    from cryptography.fernet import Fernet

    client, app = ctx
    app.state.settings = _unconfigured(settings)
    other = SecretBox(Fernet.generate_key().decode())
    await save_app_config(
        session,
        other,
        AppConfig(
            app_id=9, slug="hc", owner_login="o", client_id="c", client_secret="s",
            private_key_pem="pem",
        ),
        None,
    )
    r = await client.get("/auth/github/login")
    assert r.status_code == 503
    assert "SECRETS_KEY" in r.text


@respx.mock
async def test_callback_redirects_to_app(ctx):
    client, _ = ctx
    mock_github()
    state, _ = await start_login(client)
    r = await client.get("/auth/github/callback", params={"code": "c", "state": state})
    assert r.headers["location"] == "/app"


async def test_root_redirects_to_app(session_factory, settings):
    from healcode.api.app import create_app

    app = create_app(settings, session_factory=session_factory, enqueue=lambda j: None)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://t"
    ) as c:
        r = await c.get("/")
    assert r.status_code == 307 and r.headers["location"] == "/app"
