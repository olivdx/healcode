"""GitProvider that resolves its GitHub App credentials lazily (DB first, then env)."""

import asyncio
from collections.abc import Callable
from datetime import datetime

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from healcode.config import Settings
from healcode.github_app.config import AppConfig, resolve_app_config
from healcode.gitops.provider import GitHubAppProvider, ProviderError, _check_repo
from healcode.secrets import SecretBox


class ConfiguredGitHubProvider:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        http: httpx.AsyncClient,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._http = http
        self._now = now
        self._box = SecretBox(settings.secrets_key)
        self._lock = asyncio.Lock()
        self._config: AppConfig | None = None
        self._inner: GitHubAppProvider | None = None

    @property
    def app_config(self) -> AppConfig | None:
        return self._config

    def invalidate(self) -> None:
        self._config = None
        self._inner = None

    async def _provider(self) -> GitHubAppProvider:
        inner = self._inner
        if inner is not None:
            return inner
        async with self._lock:
            if self._inner is not None:
                return self._inner
            async with self._session_factory() as session:
                cfg = await resolve_app_config(session, self._settings, self._box)
            if cfg is None:
                raise ProviderError(None, "github app not configured")
            kwargs = {"now": self._now} if self._now is not None else {}
            self._inner = GitHubAppProvider(cfg.app_id, cfg.private_key_pem, self._http, **kwargs)
            self._config = cfg
            return self._inner

    async def ensure_config(self) -> AppConfig:
        await self._provider()
        assert self._config is not None
        return self._config

    def clone_url(self, repo_full_name: str) -> str:
        return f"https://github.com/{_check_repo(repo_full_name)}.git"

    async def installation_auth_header(self, installation_id: int) -> str:
        return await (await self._provider()).installation_auth_header(installation_id)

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
        return await (await self._provider()).open_pull_request(
            installation_id, repo_full_name, head, base, title, body, labels
        )

    async def get_installation(self, installation_id: int) -> dict:
        return await (await self._provider()).get_installation(installation_id)

    async def list_installations(self) -> list[dict]:
        return await (await self._provider()).list_installations()

    async def list_installation_repos(self, installation_id: int) -> list[str]:
        return await (await self._provider()).list_installation_repos(installation_id)

    async def list_branches(self, installation_id: int, repo_full_name: str) -> list[str]:
        return await (await self._provider()).list_branches(installation_id, repo_full_name)
