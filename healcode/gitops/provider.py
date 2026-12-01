"""Git hosting provider abstraction and the GitHub App implementation.

Tokens and the app JWT live only in memory; they never appear in logs or in
``ProviderError`` messages.
"""

import asyncio
import base64
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Protocol

import httpx
import jwt

logger = logging.getLogger(__name__)

_API = "https://api.github.com"
_API_VERSION = "2022-11-28"
_TIMEOUT = 30.0
_REFRESH_MARGIN = timedelta(minutes=5)
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_LINK_RE = re.compile(r"<([^>]*)>([^,<]*)")
_MAX_BRANCHES = 1000
_MAX_PAGES = 50


class ProviderError(Exception):
    """A provider API call failed. Never contains a token or JWT."""

    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(f"{message} (status={status})" if status is not None else message)
        self.status = status
        self.message = message


class GitProvider(Protocol):
    async def installation_auth_header(self, installation_id: int) -> str: ...

    def clone_url(self, repo_full_name: str) -> str: ...

    async def open_pull_request(
        self,
        installation_id: int,
        repo_full_name: str,
        head: str,
        base: str,
        title: str,
        body: str,
        labels: list[str],
    ) -> str: ...


@dataclass
class _CachedToken:
    token: str
    expires_at: datetime


def _check_repo(repo_full_name: str) -> str:
    if not _REPO_RE.fullmatch(repo_full_name) or ".." in repo_full_name:
        raise ValueError(f"invalid repository name: {repo_full_name!r}")
    return repo_full_name


def _github_message(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("message"), str):
            return data["message"]
    except ValueError:
        pass
    return "unexpected response"


def _next_link(resp: httpx.Response) -> str | None:
    """Return the ``rel="next"`` URL from a Link header, only if it targets the GitHub API."""
    header = resp.headers.get("link")
    if not header:
        return None
    for url, params in _LINK_RE.findall(header):
        rels = re.findall(r'rel\s*=\s*"?([^";]+)"?', params)
        if any("next" in rel.split() for rel in rels):
            if url.startswith(_API + "/"):
                return url
            logger.warning("refusing to follow pagination link to a foreign host")
            return None
    return None


class GitHubAppProvider:
    def __init__(
        self,
        app_id: int,
        private_key_pem: str,
        http: httpx.AsyncClient,
        now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._app_id = app_id
        self._private_key = private_key_pem
        self._http = http
        self._now = now
        self._tokens: dict[int, _CachedToken] = {}
        self._locks: dict[int, asyncio.Lock] = {}

    def clone_url(self, repo_full_name: str) -> str:
        return f"https://github.com/{_check_repo(repo_full_name)}.git"

    def _app_jwt(self) -> str:
        now = int(self._now().timestamp())
        return jwt.encode(
            {"iat": now - 60, "exp": now + 540, "iss": str(self._app_id)},
            self._private_key,
            algorithm="RS256",
        )

    @staticmethod
    def _headers(bearer: str) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
            "Authorization": f"Bearer {bearer}",
        }

    async def _request(
        self, method: str, url: str, bearer: str, json: dict | None = None
    ) -> httpx.Response:
        try:
            resp = await self._http.request(
                method, url, headers=self._headers(bearer), json=json, timeout=_TIMEOUT
            )
        except httpx.HTTPError as exc:
            raise ProviderError(None, f"request failed: {type(exc).__name__}") from None
        if resp.status_code >= 400:
            raise ProviderError(
                resp.status_code, f"GitHub API error: {_github_message(resp)}"
            ) from None
        return resp

    async def _installation_token(self, installation_id: int) -> str:
        cached = self._tokens.get(installation_id)
        if cached and self._now() < cached.expires_at - _REFRESH_MARGIN:
            return cached.token
        lock = self._locks.setdefault(installation_id, asyncio.Lock())
        async with lock:
            cached = self._tokens.get(installation_id)
            if cached and self._now() < cached.expires_at - _REFRESH_MARGIN:
                return cached.token
            resp = await self._request(
                "POST",
                f"{_API}/app/installations/{installation_id}/access_tokens",
                self._app_jwt(),
            )
            try:
                data = resp.json()
                token = data["token"]
                expires_at = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00"))
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except (ValueError, KeyError, TypeError, AttributeError):
                raise ProviderError(resp.status_code, "malformed access token response") from None
            self._tokens[installation_id] = _CachedToken(token, expires_at)
            return token

    async def installation_auth_header(self, installation_id: int) -> str:
        token = await self._installation_token(installation_id)
        raw = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        return f"Authorization: Basic {raw}"

    async def open_pull_request(
        self,
        installation_id: int,
        repo_full_name: str,
        head: str,
        base: str,
        title: str,
        body: str,
        labels: list[str],
    ) -> str:
        repo = _check_repo(repo_full_name)
        token = await self._installation_token(installation_id)
        resp = await self._request(
            "POST",
            f"{_API}/repos/{repo}/pulls",
            token,
            json={"title": title, "body": body, "head": head, "base": base, "draft": True},
        )
        try:
            data = resp.json()
            number = int(data["number"])
            url = str(data["html_url"])
        except (ValueError, KeyError, TypeError):
            raise ProviderError(resp.status_code, "malformed pull request response") from None
        if labels:
            try:
                await self._request(
                    "POST",
                    f"{_API}/repos/{repo}/issues/{number}/labels",
                    token,
                    json={"labels": labels},
                )
            except ProviderError as exc:
                logger.warning("failed to label PR %s#%s: %s", repo, number, exc)
        return url

    async def _json(self, resp: httpx.Response) -> object:
        try:
            return resp.json()
        except ValueError:
            raise ProviderError(resp.status_code, "malformed response") from None

    async def _paginate(self, url: str, bearer: str, key: str | None) -> list:
        """GET ``url`` and follow ``Link: rel=next``; items come from ``key`` or the top-level list."""
        items: list = []
        next_url: str | None = url
        pages = 0
        while next_url and pages < _MAX_PAGES:
            resp = await self._request("GET", next_url, bearer)
            data = await self._json(resp)
            if key is not None:
                data = data.get(key) if isinstance(data, dict) else None
            if not isinstance(data, list):
                raise ProviderError(resp.status_code, "malformed response")
            items.extend(data)
            next_url = _next_link(resp)
            pages += 1
        return items

    async def get_installation(self, installation_id: int) -> dict:
        resp = await self._request(
            "GET", f"{_API}/app/installations/{int(installation_id)}", self._app_jwt()
        )
        data = await self._json(resp)
        if not isinstance(data, dict):
            raise ProviderError(resp.status_code, "malformed response")
        return data

    async def list_installations(self) -> list[dict]:
        items = await self._paginate(f"{_API}/app/installations?per_page=100", self._app_jwt(), None)
        return [i for i in items if isinstance(i, dict)]

    async def list_installation_repos(self, installation_id: int) -> list[str]:
        token = await self._installation_token(installation_id)
        items = await self._paginate(f"{_API}/installation/repositories?per_page=100", token, "repositories")
        return [r["full_name"] for r in items if isinstance(r, dict) and isinstance(r.get("full_name"), str)]

    async def list_branches(self, installation_id: int, repo_full_name: str) -> list[str]:
        repo = _check_repo(repo_full_name)
        token = await self._installation_token(installation_id)
        names: list[str] = []
        next_url: str | None = f"{_API}/repos/{repo}/branches?per_page=100"
        pages = 0
        while next_url and len(names) < _MAX_BRANCHES and pages < _MAX_PAGES:
            resp = await self._request("GET", next_url, token)
            data = await self._json(resp)
            if not isinstance(data, list):
                raise ProviderError(resp.status_code, "malformed response")
            names.extend(b["name"] for b in data if isinstance(b, dict) and isinstance(b.get("name"), str))
            next_url = _next_link(resp)
            pages += 1
        return names[:_MAX_BRANCHES]
