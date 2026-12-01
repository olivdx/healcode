"""Runtime GitHub App configuration: stored (encrypted) in the DB, with an env fallback."""

from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.config import Settings
from healcode.db.models import GitHubAppRecord
from healcode.secrets import SecretBox, SecretError


class AppConfigError(Exception):
    """The stored app configuration is unusable. Never carries secret data."""


@dataclass(frozen=True)
class AppConfig:
    app_id: int
    slug: str | None
    owner_login: str | None
    client_id: str
    client_secret: str = field(repr=False)
    private_key_pem: str = field(repr=False)


def _bytes(value: bytes | memoryview) -> bytes:
    return bytes(value)


async def save_app_config(
    session: AsyncSession,
    box: SecretBox,
    cfg: AppConfig,
    webhook_secret: str | None,
    *,
    overwrite: bool = True,
) -> None:
    if not cfg.slug or not cfg.owner_login:
        raise ValueError("slug and owner_login are required to store a github app config")
    row = await session.get(GitHubAppRecord, 1)
    if row is None:
        row = GitHubAppRecord(id=1)
        session.add(row)
    elif not overwrite:
        raise AppConfigError("github app is already configured")
    row.app_id = cfg.app_id
    row.slug = cfg.slug
    row.owner_login = cfg.owner_login
    row.client_id = cfg.client_id
    row.client_secret_enc = box.encrypt(cfg.client_secret)
    row.private_key_enc = box.encrypt(cfg.private_key_pem)
    row.webhook_secret_enc = box.encrypt(webhook_secret) if webhook_secret is not None else None
    await session.commit()


async def resolve_app_config(
    session: AsyncSession, settings: Settings, box: SecretBox
) -> AppConfig | None:
    row = (await session.execute(select(GitHubAppRecord).where(GitHubAppRecord.id == 1))).scalar_one_or_none()
    if row is not None:
        try:
            return AppConfig(
                app_id=row.app_id,
                slug=row.slug,
                owner_login=row.owner_login,
                client_id=row.client_id,
                client_secret=box.decrypt(_bytes(row.client_secret_enc)),
                private_key_pem=box.decrypt(_bytes(row.private_key_enc)),
            )
        except SecretError:
            raise AppConfigError(
                "stored github app config cannot be decrypted; check SECRETS_KEY"
            ) from None
    if (
        settings.github_app_id is not None
        and settings.github_app_private_key
        and settings.github_oauth_client_id
        and settings.github_oauth_client_secret
    ):
        return AppConfig(
            app_id=settings.github_app_id,
            slug=None,
            owner_login=None,
            client_id=settings.github_oauth_client_id,
            client_secret=settings.github_oauth_client_secret,
            private_key_pem=settings.github_app_private_key,
        )
    return None
