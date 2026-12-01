from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from healcode.api.errors_actions import router as errors_actions_router
from healcode.api.jobs import router as jobs_router
from healcode.api.projects import router as projects_router
from healcode.auth.github_oauth import router as auth_router
from healcode.config import Settings, get_settings
from healcode.db.session import make_engine, make_session_factory
from healcode.github_app.provider import ConfiguredGitHubProvider
from healcode.github_app.routes import router as github_router
from healcode.ingest.routes import router as ingest_router
from healcode.logging import configure_logging
from healcode.secrets import SecretBox


async def _default_enqueue(job_id: UUID) -> None:
    # Imported lazily: the worker module is created in a later task.
    from healcode.worker.arq_app import enqueue_fix_job

    await enqueue_fix_job(job_id)


def create_app(
    settings: Settings | None = None,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    enqueue: Callable[[UUID], Awaitable[None]] | None = None,
) -> FastAPI:
    configure_logging()
    settings = settings or get_settings()
    if session_factory is None:
        session_factory = make_session_factory(make_engine(settings.database_url))

    uses_default_enqueue = enqueue is None
    http = httpx.AsyncClient(timeout=10.0)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        try:
            yield
        finally:
            await http.aclose()
        if uses_default_enqueue:
            from healcode.worker.arq_app import close_enqueue_pool

            await close_enqueue_pool()

    app = FastAPI(title="HealCode", lifespan=lifespan)
    app.state.settings = settings
    app.state.session_factory = session_factory
    app.state.enqueue = enqueue or _default_enqueue
    app.state.http = http
    app.state.secret_box = SecretBox(settings.secrets_key)
    app.state.github = ConfiguredGitHubProvider(session_factory, settings, http)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.public_base_url],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/app", status_code=307)

    app.include_router(auth_router)
    app.include_router(github_router)
    app.include_router(ingest_router)
    app.include_router(projects_router)
    app.include_router(jobs_router)
    app.include_router(errors_actions_router)
    return app
