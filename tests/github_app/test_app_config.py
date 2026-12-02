import pytest
from cryptography.fernet import Fernet

from healcode.github_app.config import (
    AppConfig,
    AppConfigError,
    resolve_app_config,
    save_app_config,
)
from healcode.secrets import SecretBox


def _cfg(**kw):
    base = dict(
        app_id=99,
        slug="my-app",
        owner_login="owner",
        client_id="cid",
        client_secret="SUPER-CLIENT-SECRET",
        private_key_pem="SUPER-PEM",
    )
    base.update(kw)
    return AppConfig(**base)


_ENV_FIELDS = (
    "github_app_id",
    "github_app_private_key",
    "github_oauth_client_id",
    "github_oauth_client_secret",
)


async def test_resolve_prefers_db_over_env(session, settings):
    box = SecretBox(settings.secrets_key)
    await save_app_config(session, box, _cfg(), "whsec")
    got = await resolve_app_config(session, settings, box)
    assert got == _cfg()


async def test_save_app_config_upserts(session, settings):
    box = SecretBox(settings.secrets_key)
    await save_app_config(session, box, _cfg(), None)
    await save_app_config(session, box, _cfg(app_id=100, slug="other"), "w")
    got = await resolve_app_config(session, settings, box)
    assert got.app_id == 100 and got.slug == "other"


async def test_save_requires_slug_and_owner(session, settings):
    box = SecretBox(settings.secrets_key)
    with pytest.raises(ValueError):
        await save_app_config(session, box, _cfg(slug=None), None)
    with pytest.raises(ValueError):
        await save_app_config(session, box, _cfg(owner_login=None), None)


async def test_resolve_env_fallback_requires_all_four(session, settings):
    box = SecretBox(settings.secrets_key)
    got = await resolve_app_config(session, settings, box)
    assert got is not None
    assert got.app_id == 1 and got.slug is None and got.owner_login is None
    assert got.client_id == "test-client-id"
    assert got.client_secret == "test-client-secret"
    assert got.private_key_pem == "test-pem"
    for field in _ENV_FIELDS:
        partial = settings.model_copy(update={field: None})
        assert await resolve_app_config(session, partial, box) is None


async def test_resolve_none_when_unconfigured(session, settings):
    box = SecretBox(settings.secrets_key)
    bare = settings.model_copy(update={f: None for f in _ENV_FIELDS})
    assert await resolve_app_config(session, bare, box) is None


async def test_resolve_wrong_key_raises_without_env_fallback(session, settings):
    await save_app_config(session, SecretBox(settings.secrets_key), _cfg(), None)
    other = SecretBox(Fernet.generate_key().decode())
    with pytest.raises(AppConfigError) as ei:
        await resolve_app_config(session, settings, other)
    assert "SECRETS_KEY" in str(ei.value)
    assert "SUPER" not in str(ei.value)


def test_app_config_repr_hides_secrets():
    r = repr(_cfg())
    assert "SUPER-CLIENT-SECRET" not in r
    assert "SUPER-PEM" not in r
    assert "my-app" in r
