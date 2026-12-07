"""Saved AI models, stored encrypted in the database, with an env fallback.

Several models can be saved; at most one is active and is used for fixes. Each
model keeps the health status of its last real call or connection test.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from emend.config import Settings
from emend.db.models import AIConfigRecord, AIStatus
from emend.fixer.llm import (
    LangChainLLM, LLMResult, LLMTemporarilyUnavailable, _safe_first_line,
    llm_complete_with_info,
)
from emend.secrets import SecretBox, SecretError

logger = logging.getLogger(__name__)

_MAX_DETAIL = 300
TEST_PROMPT = "Reply with the single word OK."
TEST_TIMEOUT_S = 30.0
TEST_MAX_TOKENS = 16


class LLMConfigError(Exception):
    """The stored AI configuration is unusable. Never carries the API key."""


@dataclass(frozen=True)
class LLMConfig:
    model: str
    api_key: str | None = field(default=None, repr=False)
    base_url: str | None = None
    source: str = "environment"
    id: int | None = None


_UNSET = object()


def _bytes(value: bytes | memoryview) -> bytes:
    return bytes(value)


def _decrypt(row: AIConfigRecord, box: SecretBox) -> LLMConfig:
    try:
        api_key = box.decrypt(_bytes(row.api_key_enc))
    except SecretError:
        raise LLMConfigError("stored AI config cannot be decrypted; check SECRETS_KEY") from None
    return LLMConfig(
        model=row.model, api_key=api_key, base_url=row.base_url, source="saved", id=row.id
    )


async def _active_row(session: AsyncSession) -> AIConfigRecord | None:
    return (
        await session.execute(select(AIConfigRecord).where(AIConfigRecord.is_active.is_(True)))
    ).scalar_one_or_none()


async def list_llm_configs(session: AsyncSession) -> list[AIConfigRecord]:
    """All saved models, the active one first. Keys stay encrypted."""
    rows = await session.execute(
        select(AIConfigRecord).order_by(
            AIConfigRecord.is_active.desc(), AIConfigRecord.created_at.desc(), AIConfigRecord.id.desc()
        )
    )
    return list(rows.scalars())


async def save_llm_config(
    session: AsyncSession,
    box: SecretBox,
    model: str,
    api_key: str | None,
    base_url: str | None | object = _UNSET,
) -> None:
    """Update the active model, or create it as active when none is saved."""
    stored_base = None if base_url is _UNSET else (base_url or None)
    row = await _active_row(session)
    if row is None:
        if not api_key:
            raise ValueError("api key required")
        await add_llm_config(session, box, model, api_key, stored_base, activate=True)
        return
    changed = row.model != model or bool(api_key) or (
        base_url is not _UNSET and row.base_url != stored_base
    )
    row.model = model
    if api_key:
        row.api_key_enc = box.encrypt(api_key)
    if base_url is not _UNSET:
        row.base_url = stored_base
    if changed:
        _set_status(row, AIStatus.untested, None)
    await session.commit()


async def add_llm_config(
    session: AsyncSession,
    box: SecretBox,
    model: str,
    api_key: str,
    base_url: str | None,
    *,
    activate: bool,
) -> int:
    if not api_key:
        raise ValueError("api key required")
    if activate or await _active_row(session) is None:
        activate = True
        await session.execute(
            update(AIConfigRecord).where(AIConfigRecord.is_active.is_(True)).values(is_active=False)
        )
    row = AIConfigRecord(
        model=model,
        api_key_enc=box.encrypt(api_key),
        base_url=base_url or None,
        is_active=activate,
        status=AIStatus.untested,
    )
    session.add(row)
    await session.commit()
    return row.id


async def activate_llm_config(session: AsyncSession, config_id: int) -> bool:
    row = await session.get(AIConfigRecord, config_id)
    if row is None:
        return False
    if not row.is_active:
        await session.execute(
            update(AIConfigRecord).where(AIConfigRecord.is_active.is_(True)).values(is_active=False)
        )
        await session.flush()
        row.is_active = True
        await session.commit()
    return True


async def delete_llm_config(session: AsyncSession, config_id: int) -> bool:
    """Delete a saved model that is not active. Returns False if missing or active."""
    row = await session.get(AIConfigRecord, config_id)
    if row is None or row.is_active:
        return False
    await session.delete(row)
    await session.commit()
    return True


def _set_status(row: AIConfigRecord, status: AIStatus, detail: str | None) -> None:
    row.status = status
    row.status_detail = detail[:_MAX_DETAIL] if detail else None
    row.checked_at = datetime.now(timezone.utc) if status is not AIStatus.untested else None


def status_from_exception(exc: BaseException, api_key: str | None) -> tuple[AIStatus, str]:
    """Map a failed LLM call to a status and a short detail that never holds the key."""
    if isinstance(exc, LLMTemporarilyUnavailable):
        status, detail = AIStatus.unavailable, exc.reason
    elif isinstance(exc, TimeoutError):
        status, detail = AIStatus.unavailable, "timed out"
    else:
        line = _safe_first_line(exc)
        status = AIStatus.error
        detail = type(exc).__name__ + (f": {line}" if line else "")
    if api_key:
        detail = detail.replace(api_key, "***")
    return status, detail[:_MAX_DETAIL]


async def record_llm_status(
    session: AsyncSession, config_id: int, status: AIStatus, detail: str | None
) -> None:
    row = await session.get(AIConfigRecord, config_id)
    if row is None:
        return
    _set_status(row, status, detail)
    await session.commit()


async def check_llm_config(
    session: AsyncSession,
    box: SecretBox,
    config_id: int,
    llm_factory=None,
) -> AIConfigRecord | None:
    """Send a tiny prompt with the saved model and store the result as its status."""
    row = await session.get(AIConfigRecord, config_id)
    if row is None:
        return None
    try:
        cfg = _decrypt(row, box)
    except LLMConfigError as exc:
        _set_status(row, AIStatus.error, str(exc))
        await session.commit()
        return row
    factory = llm_factory or (
        lambda c: LangChainLLM(
            c.model,
            api_key=c.api_key,
            timeout_s=TEST_TIMEOUT_S,
            base_url=c.base_url,
            max_tokens=TEST_MAX_TOKENS,
        )
    )
    try:
        await factory(cfg).complete(TEST_PROMPT)
    except Exception as exc:  # any provider failure becomes a stored status
        status, detail = status_from_exception(exc, cfg.api_key)
        _set_status(row, status, detail)
    else:
        _set_status(row, AIStatus.ok, None)
    await session.commit()
    return row


async def resolve_llm_config(
    session: AsyncSession, settings: Settings, box: SecretBox
) -> LLMConfig:
    row = await _active_row(session)
    if row is None:
        return LLMConfig(model=settings.llm_model, api_key=None, source="environment")
    return _decrypt(row, box)


class ResolvingLLM:
    """Reads the active model and key on every call, so the AI page applies without a restart.

    Records each call's outcome as the active model's status.
    """

    def __init__(
        self,
        session_factory,
        settings: Settings,
        box: SecretBox,
        inner: LangChainLLM,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._box = box
        self._inner = inner
        self._timeout_s = inner._timeout_s

    async def _record(self, cfg: LLMConfig, status: AIStatus, detail: str | None) -> None:
        if cfg.id is None:
            return
        try:
            async with self._session_factory() as session:
                await record_llm_status(session, cfg.id, status, detail)
        except Exception:  # status is best effort; never fail the fix because of it
            logger.warning("could not record AI model status", exc_info=True)

    @property
    def max_output_tokens(self) -> int | None:
        return getattr(self._inner, "max_output_tokens", None)

    async def complete(self, prompt: str) -> str:
        return (await self.complete_with_info(prompt)).text

    async def complete_with_info(self, prompt: str) -> LLMResult:
        async with self._session_factory() as session:
            cfg = await resolve_llm_config(session, self._settings, self._box)
        self._inner.configure(cfg.model, cfg.api_key, cfg.base_url)
        try:
            result = await llm_complete_with_info(self._inner, prompt)
        except Exception as exc:
            await self._record(cfg, *status_from_exception(exc, cfg.api_key))
            raise
        await self._record(cfg, AIStatus.ok, None)
        return result
