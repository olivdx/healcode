import httpx
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from healcode.github_app.config import AppConfig, save_app_config
from healcode.github_app.provider import ConfiguredGitHubProvider
from healcode.gitops.provider import GitHubAppProvider, ProviderError
from healcode.secrets import SecretBox

API = "https://api.github.com"


@pytest.fixture(scope="module")
def pem():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()


def _unconfigured(settings):
    return settings.model_copy(
        update={
            "github_app_id": None,
            "github_app_private_key": None,
            "github_oauth_client_id": None,
            "github_oauth_client_secret": None,
        }
    )


def _token_route():
    respx.post(f"{API}/app/installations/42/access_tokens").respond(
        201, json={"token": "t", "expires_at": "2099-01-01T00:00:00Z"}
    )


def _paged(pages):
    """respx side effect serving ``pages`` (list of (json, link_header|None)) by ?page=N."""

    def handler(request):
        n = int(request.url.params.get("page", "1"))
        body, link = pages[n - 1]
        return httpx.Response(200, json=body, headers={"Link": link} if link else {})

    return handler


def _link(url, rel="next"):
    return {"Link": f'<{url}>; rel="{rel}"'}


# ---- GitHubAppProvider listing calls ----


@respx.mock
async def test_list_installation_repos_paginates(pem):
    _token_route()
    respx.get(f"{API}/installation/repositories").mock(
        side_effect=_paged(
            [
                (
                    {"repositories": [{"full_name": "o/a"}, {"full_name": "o/b"}]},
                    f'<{API}/installation/repositories?per_page=100&page=2>; rel="next", '
                    f'<{API}/x>; rel="last"',
                ),
                ({"repositories": [{"full_name": "o/c"}]}, None),
            ]
        )
    )
    async with httpx.AsyncClient() as http:
        p = GitHubAppProvider(7, pem, http)
        assert await p.list_installation_repos(42) == ["o/a", "o/b", "o/c"]


@respx.mock
async def test_pagination_refuses_foreign_host(pem):
    _token_route()
    respx.get(f"{API}/installation/repositories", params={"per_page": "100"}).respond(
        200,
        json={"repositories": [{"full_name": "o/a"}]},
        headers=_link("https://evil.example/steal"),
    )
    async with httpx.AsyncClient() as http:
        p = GitHubAppProvider(7, pem, http)
        assert await p.list_installation_repos(42) == ["o/a"]


@respx.mock
async def test_list_branches_paginates_and_caps(pem):
    _token_route()
    page1 = [{"name": f"b{i}"} for i in range(600)]
    page2 = [{"name": f"c{i}"} for i in range(600)]
    respx.get(f"{API}/repos/o/r/branches").mock(
        side_effect=_paged(
            [
                (page1, f'<{API}/repos/o/r/branches?per_page=100&page=2>; rel="next"'),
                (page2, f'<{API}/repos/o/r/branches?per_page=100&page=3>; rel="next"'),
            ]
        )
    )
    async with httpx.AsyncClient() as http:
        p = GitHubAppProvider(7, pem, http)
        names = await p.list_branches(42, "o/r")
    assert len(names) == 1000
    assert names[0] == "b0" and names[-1] == "c399"


@respx.mock
async def test_get_installation_404_raises(pem):
    respx.get(f"{API}/app/installations/5").respond(404, json={"message": "Not Found"})
    async with httpx.AsyncClient() as http:
        p = GitHubAppProvider(7, pem, http)
        with pytest.raises(ProviderError) as ei:
            await p.get_installation(5)
    assert ei.value.status == 404


@respx.mock
async def test_get_and_list_installations(pem):
    respx.get(f"{API}/app/installations/5").respond(200, json={"id": 5})
    respx.get(f"{API}/app/installations", params={"per_page": "100"}).respond(
        200, json=[{"id": 5}, {"id": 6}]
    )
    async with httpx.AsyncClient() as http:
        p = GitHubAppProvider(7, pem, http)
        assert (await p.get_installation(5))["id"] == 5
        assert [i["id"] for i in await p.list_installations()] == [5, 6]


# ---- ConfiguredGitHubProvider ----


async def test_configured_provider_unconfigured_raises(session_factory, settings):
    async with httpx.AsyncClient() as http:
        cp = ConfiguredGitHubProvider(session_factory, _unconfigured(settings), http)
        with pytest.raises(ProviderError) as ei:
            await cp.list_installations()
    assert "not configured" in ei.value.message
    assert ei.value.status is None


async def test_clone_url_needs_no_config(session_factory, settings):
    async with httpx.AsyncClient() as http:
        cp = ConfiguredGitHubProvider(session_factory, _unconfigured(settings), http)
        assert cp.clone_url("o/r") == "https://github.com/o/r.git"
        with pytest.raises(ValueError):
            cp.clone_url("../x")


@respx.mock
async def test_configured_provider_caches_and_invalidate_reloads(session_factory, settings, pem):
    respx.get(f"{API}/app/installations", params={"per_page": "100"}).respond(200, json=[])
    box = SecretBox(settings.secrets_key)
    async with httpx.AsyncClient() as http:
        cp = ConfiguredGitHubProvider(session_factory, _unconfigured(settings), http)
        assert cp.app_config is None
        async with session_factory() as s:
            await save_app_config(s, box, AppConfig(11, "slug", "own", "cid", "csec", pem), None)
        cfg1 = await cp.ensure_config()
        assert cfg1.app_id == 11 and cp.app_config is cfg1
        assert await cp.list_installations() == []
        # DB changes are not seen until invalidate()
        async with session_factory() as s:
            await save_app_config(s, box, AppConfig(22, "slug", "own", "cid", "csec", pem), None)
        assert (await cp.ensure_config()).app_id == 11
        cp.invalidate()
        assert (await cp.ensure_config()).app_id == 22


async def test_invalidate_during_resolve_does_not_cache_stale(session_factory, settings, pem):
    import asyncio

    import healcode.github_app.provider as mod

    box = SecretBox(settings.secrets_key)
    async with session_factory() as s:
        await save_app_config(s, box, AppConfig(11, "slug", "own", "cid", "csec", pem), None)

    real = mod.resolve_app_config
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0

    async def slow(session, st, bx):
        nonlocal calls
        calls += 1
        result = await real(session, st, bx)
        if calls == 1:
            entered.set()
            await release.wait()
        return result

    mod.resolve_app_config = slow
    try:
        async with httpx.AsyncClient() as http:
            cp = ConfiguredGitHubProvider(session_factory, _unconfigured(settings), http)
            task = asyncio.create_task(cp.ensure_config())
            await entered.wait()
            async with session_factory() as s:
                await save_app_config(s, box, AppConfig(22, "slug", "own", "cid", "csec", pem), None)
            cp.invalidate()
            release.set()
            assert (await task).app_id == 22
            assert (await cp.ensure_config()).app_id == 22
    finally:
        mod.resolve_app_config = real


def _resp(link):
    return httpx.Response(200, headers={"Link": link} if link else {})


def test_next_link_variants():
    from healcode.gitops.provider import _next_link

    good = f"{API}/x?page=2"
    assert _next_link(_resp(f'<{API}/x?page=1>; rel="prev", <{good}>; rel="next", <{API}/z>; rel="last"')) == good
    assert _next_link(_resp(f'<{API}/x?page=1>; rel="prev", <{API}/z>; rel="last"')) is None
    assert _next_link(_resp(None)) is None
    assert _next_link(_resp('<http://api.github.com/x>; rel="next"')) is None
    assert _next_link(_resp('<https://api.github.com.evil/x>; rel="next"')) is None
    assert _next_link(_resp('<https://api.github.com@evil.example/x>; rel="next"')) is None


@respx.mock
async def test_pagination_cap_logs_warning(pem, caplog):
    _token_route()
    respx.get(f"{API}/installation/repositories").mock(
        return_value=httpx.Response(
            200,
            json={"repositories": [{"full_name": "o/a"}]},
            headers=_link(f"{API}/installation/repositories?per_page=100&page=2"),
        )
    )
    async with httpx.AsyncClient() as http:
        p = GitHubAppProvider(7, pem, http)
        with caplog.at_level("WARNING"):
            names = await p.list_installation_repos(42)
    assert len(names) == 50
    assert "truncated" in caplog.text
