"""arq wiring: the enqueue side (used by the API) and the worker settings.

Run the worker with ``arq emend.worker.arq_app.WorkerSettings``.
"""

import asyncio
import logging
import os
from typing import Any
from uuid import UUID

import httpx
from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings

from emend.config import (
    CONTEXT_MODE, IMPACT_NOTE, IMPACT_NOTE_TIMEOUT_S, RELATED_CONTEXT,
    get_settings, related_layers, validate_worker_config,
)
from emend.logging import configure_logging
from emend.db.session import make_engine, make_session_factory
from emend.fixer.ai_config import ResolvingLLM
from emend.fixer.llm import LangChainLLM
from emend.secrets import SecretBox
from emend.github_app.provider import ConfiguredGitHubProvider
from emend.db.models import JobState
from emend.worker.job import (
    JOB_TIMEOUT_S,
    Deferred,
    RedisLocker,
    WorkerDeps,
    fail_interrupted_job,
    give_up_deferred_job,
    run_fix_job,
)

DEFER_S = 30
logger = logging.getLogger(__name__)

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
    if ctx.get("job_try", 1) > 1:
        # A re-run of a job whose previous try died mid-pipeline (OOM, node loss,
        # SIGKILL) would otherwise see a non-QUEUED job, skip it and leave it active.
        if await fail_interrupted_job(UUID(job_id), ctx["deps"]):
            return JobState.FAILED.value
    try:
        state = await run_fix_job(UUID(job_id), ctx["deps"])
    except Deferred as exc:
        if ctx.get("job_try", 1) >= WorkerSettings.max_tries:
            # Out of tries: arq would drop the job and leave the DB row QUEUED forever.
            await give_up_deferred_job(
                UUID(job_id), ctx["deps"].session_factory, exc.reason
            )
            return JobState.CANCELLED.value
        raise Retry(defer=exc.delay_s if exc.delay_s is not None else DEFER_S)
    return state.value


async def on_startup(ctx: dict[str, Any]) -> None:
    validate_worker_config()
    configure_logging()
    settings = get_settings()
    http = httpx.AsyncClient(timeout=30.0)
    engine = make_engine(settings.database_url)
    session_factory = make_session_factory(engine)
    ctx["http"] = http
    ctx["engine"] = engine
    function_analyzer = None
    if CONTEXT_MODE == "function":
        try:
            function_analyzer = _build_function_analyzer()
        except Exception:
            logger.warning("function context analyzer unavailable; using line windows")
    layers = related_layers(RELATED_CONTEXT)
    if layers.intersection({"usage", "deps", "class"}) and (
        CONTEXT_MODE != "function" or function_analyzer is None
    ):
        logger.warning(
            "related layers %s need CONTEXT_MODE=function and a loaded function analyzer; "
            "they will produce no context",
            ",".join(sorted(layers)),
        )
    logger.info(
        "worker config context_mode=%s related_context=%s impact_note=%s impact_timeout_s=%g function_analyzer=%s "
        "function_languages=%s",
        "function" if function_analyzer is not None else "window",
        ",".join(sorted(layers)) or "off",
        IMPACT_NOTE,
        IMPACT_NOTE_TIMEOUT_S,
        "ready" if function_analyzer is not None else "unavailable",
        ",".join(function_analyzer.supported_languages) if function_analyzer else "none",
    )
    ctx["deps"] = WorkerDeps(
        session_factory=session_factory,
        # Resolves the GitHub App from the DB (or env) on first use, so setup through
        # the web UI takes effect without restarting the worker.
        provider=ConfiguredGitHubProvider(session_factory, settings, http),
        llm=ResolvingLLM(
            session_factory,
            settings,
            SecretBox(settings.secrets_key),
            LangChainLLM(
                settings.llm_model,
                timeout_s=settings.llm_timeout_s,
                max_tokens=settings.llm_max_output_tokens,
            ),
        ),
        locker=RedisLocker(ctx["redis"]),
        workspace_root=settings.workspace_root,
        max_context_chars=settings.llm_max_context_chars,
        function_analyzer=function_analyzer,
    )


def _build_function_analyzer():
    from emend.analysis.functions import build_default_locator

    return build_default_locator()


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
    job_timeout = JOB_TIMEOUT_S
    # Deferrals count as tries. Project locked: 80 x 30s = 40 min > the 32 min lock TTL.
    # LLM rate limited/overloaded: each deferral waits 10-600s (default 60s).
    max_tries = 80
