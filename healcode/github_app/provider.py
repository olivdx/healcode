"""GitProvider that resolves its GitHub App credentials lazily (DB first, then env)."""

import asyncio
from collections.abc import Callable
from datetime import datetime

import httpx
from fastapi import Request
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
        self._generation = 0

    @property
    def app_config(self) -> AppConfig | None:
        return self._config

    def invalidate(self) -> None:
        self._generation += 1
        self._config = None
        self._inner = None

    async def _provider(self) -> tuple[AppConfig, GitHubAppProvider]:
        async with self._lock:
            if self._config is not None and self._inner is not None:
                return self._config, self._inner
            while True:
                generation = self._generation
                async with self._session_factory() as session:
                    cfg = await resolve_app_config(session, self._settings, self._box)
                if generation != self._generation:
                    continue  # invalidated mid-read: the result may be stale
                if cfg is None:
                    raise ProviderError(None, "github app not configured")
                kwargs = {"now": self._now} if self._now is not None else {}
                inner = GitHubAppProvider(cfg.app_id, cfg.private_key_pem, self._http, **kwargs)
                self._config, self._inner = cfg, inner
                return cfg, inner

    async def ensure_config(self) -> AppConfig:
        cfg, _ = await self._provider()
        return cfg

    def clone_url(self, repo_full_name: str) -> str:
        return f"https://github.com/{_check_repo(repo_full_name)}.git"

    async def installation_auth_header(self, installation_id: int) -> str:
        return await (await self._provider())[1].installation_auth_header(installation_id)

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
        return await (await self._provider())[1].open_pull_request(
            installation_id, repo_full_name, head, base, title, body, labels
        )

    async def get_installation(self, installation_id: int) -> dict:
        return await (await self._provider())[1].get_installation(installation_id)

    async def list_installations(self) -> list[dict]:
        return await (await self._provider())[1].list_installations()

    async def list_installation_repos(self, installation_id: int) -> list[str]:
        return await (await self._provider())[1].list_installation_repos(installation_id)

    async def list_branches(self, installation_id: int, repo_full_name: str) -> list[str]:
        return await (await self._provider())[1].list_branches(installation_id, repo_full_name)


async def current_app_config(request: Request) -> AppConfig | None:
    """Resolve the GitHub App config for this request; None when unconfigured.

    Raises AppConfigError when a stored config cannot be decrypted.
    """
    state = request.app.state
    async with state.session_factory() as session:
        return await resolve_app_config(session, state.settings, state.secret_box)
