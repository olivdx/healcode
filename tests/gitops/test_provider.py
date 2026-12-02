import base64
import json
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from healcode.gitops.provider import GitHubAppProvider, ProviderError

TOKEN_URL = "https://api.github.com/app/installations/42/access_tokens"
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


@pytest.fixture(scope="module")
def keypair():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    pub = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    return pem, pub


class Clock:
    def __init__(self):
        self.t = T0

    def __call__(self):
        return self.t


def _token_json(token="tok-1", expires=None):
    expires = expires or (T0 + timedelta(hours=1))
    return {"token": token, "expires_at": expires.strftime("%Y-%m-%dT%H:%M:%SZ")}


def _make(keypair, clock=None):
    http = httpx.AsyncClient()
    return http, GitHubAppProvider(7, keypair[0], http, now=clock or Clock())


@respx.mock
async def test_installation_token_requested_with_valid_app_jwt(keypair):
    route = respx.post(TOKEN_URL).respond(201, json=_token_json("tok-abc"))
    http, p = _make(keypair)
    async with http:
        header = await p.installation_auth_header(42)
    assert header == "Authorization: Basic " + base64.b64encode(b"x-access-token:tok-abc").decode()
    req = route.calls.last.request
    assert req.headers["accept"] == "application/vnd.github+json"
    assert req.headers["x-github-api-version"] == "2022-11-28"
    scheme, _, app_jwt = req.headers["authorization"].partition(" ")
    assert scheme == "Bearer"
    claims = jwt.decode(
        app_jwt,
        keypair[1],
        algorithms=["RS256"],
        options={"verify_exp": False, "verify_iat": False, "verify_iss": False},
    )
    assert str(claims["iss"]) == "7"
    now = int(T0.timestamp())
    assert claims["iat"] == now - 60
    assert claims["exp"] == now + 540


@respx.mock
async def test_installation_token_cached(keypair):
    route = respx.post(TOKEN_URL).respond(201, json=_token_json())
    http, p = _make(keypair)
    async with http:
        a = await p.installation_auth_header(42)
        b = await p.installation_auth_header(42)
    assert a == b
    assert route.call_count == 1


@respx.mock
async def test_installation_token_refreshed_after_expiry(keypair):
    clock = Clock()
    route = respx.post(TOKEN_URL).mock(
        side_effect=[
            httpx.Response(201, json=_token_json("tok-1")),
            httpx.Response(201, json=_token_json("tok-2", T0 + timedelta(hours=2))),
        ]
    )
    http, p = _make(keypair, clock)
    async with http:
        h1 = await p.installation_auth_header(42)
        clock.t = T0 + timedelta(minutes=54)
        assert await p.installation_auth_header(42) == h1
        clock.t = T0 + timedelta(minutes=56)  # within 5 min of expiry
        h2 = await p.installation_auth_header(42)
    assert route.call_count == 2
    assert h1 != h2
    assert base64.b64encode(b"x-access-token:tok-2").decode() in h2


@respx.mock
async def test_open_pull_request_is_draft_and_labeled(keypair):
    respx.post(TOKEN_URL).respond(201, json=_token_json("tok-xyz"))
    pr = respx.post("https://api.github.com/repos/acme/app/pulls").respond(
        201, json={"number": 5, "html_url": "https://github.com/acme/app/pull/5"}
    )
    lab = respx.post("https://api.github.com/repos/acme/app/issues/5/labels").respond(200, json=[])
    http, p = _make(keypair)
    async with http:
        url = await p.open_pull_request(
            42, "acme/app", "healcode/x", "main", "T", "B", ["healcode:unverified"]
        )
    assert url == "https://github.com/acme/app/pull/5"
    body = json.loads(pr.calls.last.request.content)
    assert body == {"title": "T", "body": "B", "head": "healcode/x", "base": "main", "draft": True}
    assert pr.calls.last.request.headers["authorization"] == "Bearer tok-xyz"
    assert json.loads(lab.calls.last.request.content) == {"labels": ["healcode:unverified"]}


@respx.mock
async def test_label_failure_still_returns_pr_url(keypair):
    respx.post(TOKEN_URL).respond(201, json=_token_json())
    respx.post("https://api.github.com/repos/acme/app/pulls").respond(
        201, json={"number": 5, "html_url": "https://github.com/acme/app/pull/5"}
    )
    respx.post("https://api.github.com/repos/acme/app/issues/5/labels").respond(
        500, json={"message": "boom"}
    )
    http, p = _make(keypair)
    async with http:
        url = await p.open_pull_request(42, "acme/app", "h", "main", "T", "B", ["l"])
    assert url == "https://github.com/acme/app/pull/5"


@respx.mock
async def test_existing_pr_raises_provider_error(keypair):
    respx.post(TOKEN_URL).respond(201, json=_token_json())
    respx.post("https://api.github.com/repos/acme/app/pulls").respond(
        422, json={"message": "Validation Failed: A pull request already exists"}
    )
    http, p = _make(keypair)
    async with http:
        with pytest.raises(ProviderError) as ei:
            await p.open_pull_request(42, "acme/app", "h", "main", "T", "B", [])
    assert ei.value.status == 422


@respx.mock
async def test_github_error_raises_provider_error_without_token_in_message(keypair):
    respx.post(TOKEN_URL).respond(401, json={"message": "Bad credentials"})
    http, p = _make(keypair)
    async with http:
        with pytest.raises(ProviderError) as ei:
            await p.installation_auth_header(42)
    msg = str(ei.value)
    assert "401" in msg and "Bad credentials" in msg
    assert "eyJ" not in msg and "BEGIN" not in msg
    assert ei.value.__cause__ is None and ei.value.__suppress_context__


@pytest.mark.parametrize("bad", ["acme", "a/b/c", "../x", "acme/app;rm", "a b/c", ""])
async def test_invalid_repo_name_rejected(keypair, bad):
    http, p = _make(keypair)
    async with http:
        with pytest.raises(ValueError):
            p.clone_url(bad)
        with pytest.raises(ValueError):
            await p.open_pull_request(42, bad, "h", "main", "T", "B", [])


async def test_clone_url(keypair):
    http, p = _make(keypair)
    async with http:
        assert p.clone_url("acme/app") == "https://github.com/acme/app.git"
