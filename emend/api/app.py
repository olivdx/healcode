from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from uuid import UUID

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from emend.api.errors_actions import router as errors_actions_router
from emend.api.jobs import router as jobs_router
from emend.api.projects import router as projects_router
from emend.auth.github_oauth import router as auth_router
from emend.config import Settings, get_settings
from emend.db.session import make_engine, make_session_factory
from emend.github_app.provider import ConfiguredGitHubProvider
from emend.github_app.routes import router as github_router
from emend.ingest.routes import router as ingest_router
from emend.logging import configure_logging
from emend.github_app.config import AppConfigError
from emend.secrets import SecretBox
from emend.web.csrf import CookieApiCsrfMiddleware
from emend.web.deps import UiError, UiRedirect
from emend.web.routes import router as web_router
from emend.web.templating import STATIC_DIR, render


async def _default_enqueue(job_id: UUID) -> None:
    # Imported lazily: the worker module is created in a later task.
    from emend.worker.arq_app import enqueue_fix_job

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
            from emend.worker.arq_app import close_enqueue_pool

            await close_enqueue_pool()

    app = FastAPI(title="Emend", lifespan=lifespan)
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

    app.add_middleware(CookieApiCsrfMiddleware)

    @app.middleware("http")
    async def security_headers(request: Request, call_next) -> Response:
        response = await call_next(request)
        content_type = response.headers.get("content-type", "")
        # Some Edge document modes ignore a stylesheet whose type includes a charset.
        if content_type.startswith("text/css"):
            response.headers["content-type"] = "text/css"
            response.headers["cache-control"] = "no-cache"
        if content_type.startswith("text/html"):
            # default-src does not cover form-action (left unrestricted on purpose: the setup
            # manifest form POSTs to github.com); frame-ancestors blocks clickjacking.
            response.headers["Content-Security-Policy"] = "default-src 'self'; frame-ancestors 'none'"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "same-origin"
        return response

    @app.exception_handler(UiRedirect)
    async def ui_redirect_handler(request: Request, exc: UiRedirect) -> Response:
        if request.headers.get("HX-Request") == "true":
            return Response(status_code=200, headers={"HX-Redirect": exc.location})
        return RedirectResponse(exc.location, status_code=303)

    @app.exception_handler(UiError)
    async def ui_error_handler(request: Request, exc: UiError) -> Response:
        path = request.url.path
        if request.headers.get("HX-Request") == "true" and (path == "/app" or path.startswith("/app/")):
            # HTMX swaps only 2xx: answer with an inline alert so the click gives feedback.
            response = await render(request, "partials/inline_error.html", message=exc.message)
            response.headers["HX-Retarget"] = "#flash"
            response.headers["HX-Reswap"] = "innerHTML"
            return response
        return await render(request, "error.html", status_code=exc.status_code, message=exc.message)

    @app.exception_handler(AppConfigError)
    async def app_config_error_handler(request: Request, _: AppConfigError) -> Response:
        if request.url.path == "/app" or request.url.path.startswith("/app/"):
            return await render(
                request,
                "error.html",
                status_code=503,
                message="The GitHub App configuration is currently unavailable.",
            )
        return JSONResponse(status_code=503, content={"detail": "github app config unavailable"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/app", status_code=307)

    app.include_router(web_router)
    app.include_router(auth_router)
    app.include_router(github_router)
    app.include_router(ingest_router)
    app.include_router(projects_router)
    app.include_router(jobs_router)
    app.include_router(errors_actions_router)
    return app
