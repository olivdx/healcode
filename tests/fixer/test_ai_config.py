import pytest
from cryptography.fernet import Fernet

from emend.fixer.ai_config import LLMConfigError, resolve_llm_config, save_llm_config
from emend.secrets import SecretBox


async def test_resolve_uses_env_until_a_key_is_saved(session_factory, settings):
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        cfg = await resolve_llm_config(session, settings, box)
    assert cfg.source == "environment"
    assert cfg.model == settings.llm_model
    assert cfg.api_key is None

    async with session_factory() as session:
        await save_llm_config(session, box, "openai:gpt-4o", "sk-test-key-value")
    async with session_factory() as session:
        saved = await resolve_llm_config(session, settings, box)
    assert saved.source == "saved"
    assert saved.model == "openai:gpt-4o"
    assert saved.api_key == "sk-test-key-value"
    assert saved.base_url is None


async def test_openrouter_base_url_is_stored(session_factory, settings):
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        await save_llm_config(
            session, box, "openai:openrouter/free", "sk-or-test-key", "https://openrouter.ai/api/v1"
        )
    async with session_factory() as session:
        saved = await resolve_llm_config(session, settings, box)
    assert saved.model == "openai:openrouter/free"
    assert saved.base_url == "https://openrouter.ai/api/v1"


async def test_blank_key_keeps_the_saved_one(session_factory, settings):
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        await save_llm_config(session, box, "openai:gpt-4o", "sk-test-key-value")
        await save_llm_config(session, box, "anthropic:claude-sonnet-4-5", None)
    async with session_factory() as session:
        saved = await resolve_llm_config(session, settings, box)
    assert saved.model == "anthropic:claude-sonnet-4-5"
    assert saved.api_key == "sk-test-key-value"


async def test_undecryptable_config_raises_without_the_key(session_factory, settings):
    async with session_factory() as session:
        await save_llm_config(
            session, SecretBox(Fernet.generate_key().decode()), "openai:gpt-4o", "sk-secret-value"
        )
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        with pytest.raises(LLMConfigError) as exc:
            await resolve_llm_config(session, settings, box)
    assert "SECRETS_KEY" in str(exc.value)
    assert "sk-secret-value" not in str(exc.value)


from emend.db.models import AIStatus
from emend.fixer.ai_config import (
    ResolvingLLM,
    activate_llm_config,
    add_llm_config,
    check_llm_config,
    delete_llm_config,
    list_llm_configs,
)
from emend.fixer.llm import LLMTemporarilyUnavailable


async def test_models_list_and_switch_active(session_factory, settings):
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        first = await add_llm_config(session, box, "openai:gpt-4o", "sk-first-key", None, activate=False)
        second = await add_llm_config(session, box, "anthropic:claude-sonnet-4-5", "sk-second-key", None, activate=False)
    async with session_factory() as session:
        rows = await list_llm_configs(session)
        assert [r.id for r in rows if r.is_active] == [first]  # first saved becomes active
        assert {r.id for r in rows} == {first, second}
        assert await activate_llm_config(session, second)
    async with session_factory() as session:
        cfg = await resolve_llm_config(session, settings, box)
        assert (cfg.id, cfg.model, cfg.api_key) == (second, "anthropic:claude-sonnet-4-5", "sk-second-key")
        assert not await delete_llm_config(session, second)  # active cannot be deleted
        assert await delete_llm_config(session, first)
        assert [r.id for r in await list_llm_configs(session)] == [second]


class _FakeLLM:
    def __init__(self, exc=None):
        self.exc = exc
        self._timeout_s = 10

    def configure(self, *a):
        pass

    async def complete(self, prompt):
        if self.exc:
            raise self.exc
        return "OK"


async def test_check_records_status_without_the_key(session_factory, settings):
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        cid = await add_llm_config(session, box, "openai:gpt-4o", "sk-leaky-key-123", None, activate=True)
    async with session_factory() as session:
        row = await check_llm_config(
            session, box, cid, lambda c: _FakeLLM(RuntimeError("bad key sk-leaky-key-123"))
        )
        assert row.status is AIStatus.error
        assert "sk-leaky-key-123" not in row.status_detail
        assert row.checked_at is not None
    async with session_factory() as session:
        row = await check_llm_config(session, box, cid, lambda c: _FakeLLM())
        assert row.status is AIStatus.ok and row.status_detail is None


async def test_real_calls_update_the_active_status(session_factory, settings):
    box = SecretBox(settings.secrets_key)
    async with session_factory() as session:
        cid = await add_llm_config(session, box, "openai:gpt-4o", "sk-some-key", None, activate=True)
    failing = ResolvingLLM(
        session_factory, settings, box, _FakeLLM(LLMTemporarilyUnavailable(30, "rate limited (RateLimitError)", "rate limited"))
    )
    with pytest.raises(LLMTemporarilyUnavailable):
        await failing.complete("hi")
    async with session_factory() as session:
        rows = await list_llm_configs(session)
        assert rows[0].id == cid and rows[0].status is AIStatus.unavailable
        assert "rate limited" in rows[0].status_detail
    assert await ResolvingLLM(session_factory, settings, box, _FakeLLM()).complete("hi") == "OK"
    async with session_factory() as session:
        assert (await list_llm_configs(session))[0].status is AIStatus.ok
