"""arq wiring: the enqueue side (used by the API) and the worker settings.

Run the worker with ``arq healcode.worker.arq_app.WorkerSettings``.
"""

import asyncio
import os
from typing import Any
from uuid import UUID

import httpx
from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings

from healcode.config import get_settings
from healcode.db.session import make_engine, make_session_factory
from healcode.fixer.llm import LangChainLLM
from healcode.gitops.provider import GitHubAppProvider
from healcode.db.models import JobState
from healcode.worker.job import (
    Deferred,
    RedisLocker,
    WorkerDeps,
    give_up_deferred_job,
    run_fix_job,
)

DEFER_S = 30

_pool: ArqRedis | None = None
_pool_lock = asyncio.Lock()


async def _get_pool() -> ArqRedis:
    global _pool
    async with _pool_lock:
        if _pool is None:
            settings = get_settings()
            _pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        return _pool


async def close_enqueue_pool() -> None:
    global _pool
    async with _pool_lock:
        pool, _pool = _pool, None
    if pool is not None:
        await pool.aclose()


async def enqueue_fix_job(job_id: UUID) -> None:
    pool = await _get_pool()
    # ``None`` means a job with this id is already queued/running: treat as success.
    await pool.enqueue_job("fix_job", str(job_id), _job_id=f"fix:{job_id}")


async def fix_job(ctx: dict[str, Any], job_id: str) -> str:
    try:
        state = await run_fix_job(UUID(job_id), ctx["deps"])
    except Deferred:
        if ctx.get("job_try", 1) >= WorkerSettings.max_tries:
            # Out of tries: arq would drop the job and leave the DB row QUEUED forever.
            await give_up_deferred_job(UUID(job_id), ctx["deps"].session_factory)
            return JobState.CANCELLED.value
        raise Retry(defer=DEFER_S)
    return state.value


async def on_startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    http = httpx.AsyncClient(timeout=30.0)
    engine = make_engine(settings.database_url)
    ctx["http"] = http
    ctx["engine"] = engine
    ctx["deps"] = WorkerDeps(
        session_factory=make_session_factory(engine),
        provider=GitHubAppProvider(
            settings.github_app_id, settings.github_app_private_key, http
        ),
        llm=LangChainLLM(settings.llm_model),
        locker=RedisLocker(ctx["redis"]),
        workspace_root=settings.workspace_root,
    )


async def on_shutdown(ctx: dict[str, Any]) -> None:
    await ctx["http"].aclose()
    await ctx["engine"].dispose()


class WorkerSettings:
    functions = [fix_job]
    on_startup = on_startup
    on_shutdown = on_shutdown
    # arq reads this class at import time, so the Redis DSN comes straight from the
    # REDIS_URL environment variable (same name/default as Settings.redis_url)
    # instead of from get_settings(), which would require every other setting here.
    redis_settings = RedisSettings.from_dsn(
        os.environ.get("REDIS_URL", "redis://localhost:6379")
    )
    max_jobs = 4
    job_timeout = 1800
    # Deferrals (project locked) count as tries: 80 x 30s = 40 min > the 30 min lock TTL.
    max_tries = 80
