"""Server-rendered UI routes under /app."""

import logging

from uuid import UUID

import re

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from emend.api.errors_actions import GroupActionConflict, GroupNotFound, set_group_status
from emend.api.jobs import BLOCKING_GROUP_STATES, CancelConflict, FixConflict, cancel_queued_job, manual_fix_group
from emend.api.projects import (
    REPO_RE,
    ProjectCreate,
    ProjectPatch,
    create_project_record,
    ingest_url,
    rotate_project_key,
    update_project_settings,
)
from emend.auth.deps import SESSION_COOKIE
from emend.auth.github_oauth import _app_config_or_503, _secure
from emend.db.models import (
    ACTIVE_JOB_STATES,
    GUARDRAIL_DEFAULTS,
    ErrorGroup,
    FixJob,
    GitHubInstallation,
    GroupStatus,
    JobAttempt,
    JobState,
    Project,
    User,
)
from emend.db.session import get_session
from emend.fixer.ai_config import (
    LLMConfigError,
    activate_llm_config,
    add_llm_config,
    check_llm_config,
    delete_llm_config,
    list_llm_configs,
    resolve_llm_config,
    save_llm_config,
)
from emend.github_app.config import AppConfigError
from emend.github_app.routes import SyncError, sync_installation_rows
from emend.gitops.provider import ProviderError
from emend.ingest.service import EnqueueError
from emend.web.csrf import verify_csrf
from emend.web.deps import LOGIN_PATH, UiError, ui_admin, ui_user
from emend.web.templating import render

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/app")

PROVIDER_ERROR = "Could not load data from GitHub. Please try again later."
ENQUEUE_ERROR = "Could not enqueue the job: the queue is temporarily unavailable. Please try again later."
ERRORS_PAGE_SIZE = 50
JOBS_LIMIT = 20
ROW_ACTIONS = ("fix", "ignore", "reopen")
NO_STORE = {"Cache-Control": "no-store"}
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,99}$")
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,40}:[A-Za-z0-9][A-Za-z0-9._:/-]{0,200}$")


@router.get("/login", response_model=None)
async def login_page(request: Request) -> HTMLResponse:
    cfg = await _app_config_or_503(request)
    if isinstance(cfg, HTMLResponse):
        return cfg
    return await render(request, "login.html")


@router.post("/logout", dependencies=[Depends(verify_csrf)])
async def logout(request: Request) -> RedirectResponse:
    response = RedirectResponse(LOGIN_PATH, status_code=303)
    response.delete_cookie(
        SESSION_COOKIE,
        httponly=True,
        samesite="lax",
        secure=_secure(request.app.state.settings),
    )
    return response


@router.get("", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    user: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    projects = (await session.execute(select(Project).order_by(Project.created_at))).scalars().all()
    open_counts = dict(
        (
            await session.execute(
                select(ErrorGroup.project_id, func.count())
                .where(ErrorGroup.status == GroupStatus.open)
                .group_by(ErrorGroup.project_id)
            )
        ).all()
    )
    ranked = select(
        FixJob.project_id,
        FixJob.state,
        func.row_number()
        .over(partition_by=FixJob.project_id, order_by=(FixJob.created_at.desc(), FixJob.id))
        .label("rn"),
    ).subquery()
    last_jobs = dict(
        (
            await session.execute(
                select(ranked.c.project_id, ranked.c.state).where(ranked.c.rn == 1)
            )
        ).all()
    )
    rows = [
        {
            "id": p.id,
            "name": p.name,
            "repo": p.repo_full_name,
            "branch": p.base_branch,
            "mode": p.mode.value,
            "open_groups": open_counts.get(p.id, 0),
            "last_job": last_jobs[p.id].value if p.id in last_jobs else None,
        }
        for p in projects
    ]
    return await render(request, "dashboard.html", user=user, rows=rows)


async def _allowed_installations(
    request: Request, session: AsyncSession
) -> list[GitHubInstallation]:
    org = request.app.state.settings.allowed_github_org.lower()
    rows = (
        await session.execute(
            select(GitHubInstallation)
            .where(func.lower(GitHubInstallation.account_login) == org)
            .where(GitHubInstallation.suspended.is_(False))
            .order_by(GitHubInstallation.id)
        )
    ).scalars()
    return list(rows)


async def _allowed_installation_id(
    request: Request, session: AsyncSession, raw: str | None
) -> int | None:
    if not raw or not raw.isascii() or not raw.isdigit():
        return None
    installation_id = int(raw)
    allowed = {i.id for i in await _allowed_installations(request, session)}
    return installation_id if installation_id in allowed else None


async def _public_app(request: Request) -> tuple[dict[str, object] | None, str | None]:
    """Public GitHub App fields and a validated install URL (never secrets)."""
    try:
        cfg = await request.app.state.github.ensure_config()
    except (ProviderError, AppConfigError):
        return None, None
    info = {
        "slug": cfg.slug,
        "owner_login": cfg.owner_login,
        "app_id": cfg.app_id,
        "client_id": cfg.client_id,
    }
    url = (
        f"https://github.com/apps/{cfg.slug}/installations/new"
        if cfg.slug and SLUG_RE.match(cfg.slug)
        else None
    )
    return info, url


async def _install_url(request: Request) -> str | None:
    return (await _public_app(request))[1]


async def _new_form(
    request: Request,
    user: User,
    session: AsyncSession,
    *,
    form: dict[str, str] | None = None,
    error: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    installations = await _allowed_installations(request, session)
    install_url = None if installations else await _install_url(request)
    return await render(
        request,
        "project_new.html",
        status_code=status_code,
        user=user,
        installations=installations,
        install_url=install_url,
        form=form or {},
        error=error,
    )


@router.get("/projects/new", response_class=HTMLResponse)
async def project_new(
    request: Request,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    return await _new_form(request, user, session)


@router.get("/partials/repos", response_class=HTMLResponse)
async def repos_partial(
    request: Request,
    installation_id: str | None = None,
    _: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    if not installation_id:
        return await render(request, "partials/repo_select.html", empty=True)
    iid = await _allowed_installation_id(request, session, installation_id)
    if iid is None:
        return await render(request, "partials/repo_select.html", error="Invalid installation.")
    try:
        repos = await request.app.state.github.list_installation_repos(iid)
    except (ProviderError, AppConfigError):
        logger.warning("listing installation repos failed", exc_info=True)
        return await render(request, "partials/repo_select.html", error=PROVIDER_ERROR)
    return await render(request, "partials/repo_select.html", repos=repos)


@router.get("/partials/branches", response_class=HTMLResponse)
async def branches_partial(
    request: Request,
    installation_id: str | None = None,
    repo: str = "",
    _: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    iid = await _allowed_installation_id(request, session, installation_id)
    if iid is None or not REPO_RE.match(repo):
        return await render(request, "partials/branch_select.html", error="Invalid repo.")
    try:
        branches = await request.app.state.github.list_branches(iid, repo)
    except (ProviderError, AppConfigError):
        logger.warning("listing branches failed", exc_info=True)
        return await render(request, "partials/branch_select.html", error=PROVIDER_ERROR)
    default = "main" if "main" in branches else None
    return await render(request, "partials/branch_select.html", branches=branches, default=default)


@router.post("/projects", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
async def create_project(
    request: Request,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    raw = await request.form()
    form = {k: v for k, v in raw.items() if isinstance(v, str) and k != "csrf_token"}

    async def reject(message: str) -> HTMLResponse:
        return await _new_form(request, user, session, form=form, error=message, status_code=400)

    iid = await _allowed_installation_id(request, session, form.get("installation_id"))
    if iid is None:
        return await reject("Invalid or disallowed installation.")
    repo = form.get("repo", "")
    if not REPO_RE.match(repo):
        return await reject("Invalid repo.")
    branch = form.get("base_branch", "")
    try:
        data = ProjectCreate.model_validate(
            {
                "name": form.get("name", "").strip() or repo.split("/")[1],
                "repo_full_name": repo,
                "github_installation_id": iid,
                "base_branch": branch,
                "mode": form.get("mode", "pr"),
            }
        )
    except ValidationError:
        return await reject("Invalid data.")
    github = request.app.state.github
    try:
        if repo not in await github.list_installation_repos(iid):
            return await reject("The repo does not belong to the selected installation.")
        if branch not in await github.list_branches(iid, repo):
            return await reject("The branch does not exist in the repo.")
    except (ProviderError, AppConfigError):
        logger.warning("validating project against github failed", exc_info=True)
        return await reject(PROVIDER_ERROR)
    project, key = await create_project_record(session, data)
    response = await render(
        request,
        "project_created.html",
        user=user,
        project=project,
        ingest_url=ingest_url(request, project),
        ingest_key=key,
    )
    response.headers.update(NO_STORE)
    return response


def _mappings_text(project: Project) -> str:
    return "\n".join(f"{m['from']} => {m['to']}" for m in project.path_mappings or [])


def _settings_form(project: Project) -> dict[str, str]:
    form = {
        "base_branch": project.base_branch,
        "mode": project.mode.value,
        "path_mappings": _mappings_text(project),
    }
    for name in GUARDRAIL_DEFAULTS:
        value = (project.guardrails or {}).get(name)
        form[name] = "" if value is None else str(value)
    return form


def _parse_settings(form: dict[str, str]) -> tuple[ProjectPatch | None, dict[str, str]]:
    """Turn the settings form into a ProjectPatch, reporting problems per field."""
    errors: dict[str, str] = {}
    mappings: list[dict[str, str]] = []
    for n, line in enumerate(form.get("path_mappings", "").splitlines(), start=1):
        if not line.strip():
            continue
        left, sep, right = line.partition("=>")
        if not sep or not left.strip() or not right.strip():
            errors["path_mappings"] = f"Line {n} must be in the form: from => to."
            break
        mappings.append({"from": left.strip(), "to": right.strip()})
    guardrails: dict[str, int] = {}
    for name in GUARDRAIL_DEFAULTS:
        raw = form.get(name, "").strip()
        if not raw:
            continue
        if not raw.isascii() or not raw.isdigit() or len(raw) > 9:
            errors[name] = "Must be a positive integer."
        else:
            guardrails[name] = int(raw)
    if errors:
        return None, errors
    try:
        patch = ProjectPatch.model_validate(
            {
                "base_branch": form.get("base_branch", "").strip(),
                "mode": form.get("mode", ""),
                "path_mappings": mappings,
                "guardrails": guardrails,
            }
        )
    except ValidationError as exc:
        for err in exc.errors():
            loc = err["loc"]
            field = str(loc[1]) if loc[0] == "guardrails" and len(loc) > 1 else str(loc[0])
            errors.setdefault(field, "Invalid value.")
        return None, errors
    return patch, errors


async def _detail_page(
    request: Request,
    user: User,
    session: AsyncSession,
    project: Project,
    *,
    page: int = 1,
    form: dict[str, str] | None = None,
    field_errors: dict[str, str] | None = None,
    saved: bool = False,
    status_code: int = 200,
) -> HTMLResponse:
    rows = (
        (
            await session.execute(
                select(ErrorGroup)
                .where(ErrorGroup.project_id == project.id)
                .order_by(ErrorGroup.last_seen.desc(), ErrorGroup.id)
                .limit(ERRORS_PAGE_SIZE + 1)
                .offset((page - 1) * ERRORS_PAGE_SIZE)
            )
        )
        .scalars()
        .all()
    )
    jobs = (
        (
            await session.execute(
                select(FixJob)
                .where(FixJob.project_id == project.id)
                .order_by(FixJob.created_at.desc(), FixJob.id)
                .limit(JOBS_LIMIT)
            )
        )
        .scalars()
        .all()
    )
    return await render(
        request,
        "project_detail.html",
        status_code=status_code,
        user=user,
        project=project,
        ingest_url=ingest_url(request, project),
        groups=rows[:ERRORS_PAGE_SIZE],
        has_next=len(rows) > ERRORS_PAGE_SIZE,
        page=page,
        jobs=jobs,
        form=form if form is not None else _settings_form(project),
        field_errors=field_errors or {},
        guardrail_defaults=GUARDRAIL_DEFAULTS,
        saved=saved,
        is_admin=user.role.value == "admin",
    )


async def _project_or_404(session: AsyncSession, project_id: UUID) -> Project:
    project = await session.get(Project, project_id)
    if project is None:
        raise UiError(404, "Project not found.")
    return project


@router.get("/projects/{project_id}", response_class=HTMLResponse)
async def project_detail(
    request: Request,
    project_id: UUID,
    page: str = "1",
    user: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    project = await _project_or_404(session, project_id)
    number = int(page) if page.isascii() and page.isdigit() and 0 < int(page) < 10**6 else 1
    return await _detail_page(request, user, session, project, page=number)


@router.post(
    "/projects/{project_id}/settings",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_csrf)],
)
async def update_settings(
    request: Request,
    project_id: UUID,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    project = await _project_or_404(session, project_id)
    raw = await request.form()
    form = {k: v for k, v in raw.items() if isinstance(v, str) and k != "csrf_token"}
    patch, errors = _parse_settings(form)
    if patch is None:
        return await _detail_page(
            request, user, session, project, form=form, field_errors=errors, status_code=422
        )
    project = await update_project_settings(session, project, patch)
    return await _detail_page(request, user, session, project, saved=True)


@router.post(
    "/projects/{project_id}/rotate-key",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_csrf)],
)
async def rotate_key(
    request: Request,
    project_id: UUID,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    project = await _project_or_404(session, project_id)
    key = await rotate_project_key(session, project)
    response = await render(
        request,
        "project_created.html",
        user=user,
        project=project,
        ingest_url=ingest_url(request, project),
        ingest_key=key,
        heading="New ingest key",
    )
    response.headers.update(NO_STORE)
    return response


async def _fresh_group(session: AsyncSession, project_id: UUID, group_id: UUID) -> ErrorGroup:
    group = (
        await session.execute(
            select(ErrorGroup)
            .where(ErrorGroup.id == group_id, ErrorGroup.project_id == project_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if group is None:
        raise UiError(404, "Error group not found.")
    return group


@router.post(
    "/projects/{project_id}/errors/{group_id}/{action}",
    response_class=HTMLResponse,
    dependencies=[Depends(verify_csrf)],
)
async def error_action(
    request: Request,
    project_id: UUID,
    group_id: UUID,
    action: str,
    _: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    if action not in ROW_ACTIONS:
        raise UiError(404, "Action does not exist.")
    await _project_or_404(session, project_id)
    group = await _fresh_group(session, project_id, group_id)
    message: str | None = None
    try:
        if action == "fix":
            await manual_fix_group(request.app.state.enqueue, session, group)
        elif action == "ignore":
            await set_group_status(session, project_id, group_id, "ignore")
        else:
            await set_group_status(session, project_id, group_id, "reopen")
    except GroupNotFound:
        raise UiError(404, "Error group not found.") from None
    except FixConflict as exc:
        message = exc.detail
    except GroupActionConflict as exc:
        message = exc.reason
    except EnqueueError:
        logger.warning("enqueue failed for manual fix", exc_info=True)
        message = ENQUEUE_ERROR
    group = await _fresh_group(session, project_id, group_id)
    return await render(
        request, "partials/error_row.html", g=group, project_id=project_id, message=message
    )


async def _job_or_404(session: AsyncSession, job_id: UUID) -> FixJob:
    job = (
        await session.execute(
            select(FixJob).where(FixJob.id == job_id).execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if job is None:
        raise UiError(404, "Job not found.")
    return job


async def _status_ctx(session: AsyncSession, job: FixJob) -> dict[str, object]:
    active = job.state in ACTIVE_JOB_STATES
    group = await session.get(ErrorGroup, job.group_id)
    blocked = group is not None and group.status in BLOCKING_GROUP_STATES
    ignored = group is not None and group.status == GroupStatus.ignored
    return {
        "job": job,
        "active": active,
        "can_cancel": job.state == JobState.QUEUED,
        "can_retry": not active and not blocked and not ignored,
    }


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request") == "true"


def _job_redirect(request: Request, job_id: UUID) -> Response:
    location = f"/app/jobs/{job_id}"
    if _is_htmx(request):
        return Response(status_code=200, headers={"HX-Redirect": location})
    return RedirectResponse(location, status_code=303)


@router.get("/jobs/{job_id}", response_class=HTMLResponse)
async def job_detail(
    request: Request,
    job_id: UUID,
    user: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    job = await _job_or_404(session, job_id)
    attempts = (
        (
            await session.execute(
                select(JobAttempt).where(JobAttempt.job_id == job_id).order_by(JobAttempt.n)
            )
        )
        .scalars()
        .all()
    )
    return await render(
        request, "job_detail.html", user=user, attempts=attempts, **await _status_ctx(session, job)
    )


@router.get("/jobs/{job_id}/status", response_class=HTMLResponse)
async def job_status(
    request: Request,
    job_id: UUID,
    _: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    job = await _job_or_404(session, job_id)
    return await render(request, "partials/job_status.html", **await _status_ctx(session, job))


@router.post("/jobs/{job_id}/retry", dependencies=[Depends(verify_csrf)])
async def retry_job(
    request: Request,
    job_id: UUID,
    _: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    job = await _job_or_404(session, job_id)
    group = await _fresh_group(session, job.project_id, job.group_id)
    try:
        new_job = await manual_fix_group(request.app.state.enqueue, session, group)
    except FixConflict as exc:
        raise UiError(409, exc.detail) from None
    except EnqueueError:
        logger.warning("enqueue failed for retry", exc_info=True)
        raise UiError(503, ENQUEUE_ERROR) from None
    return _job_redirect(request, new_job.id)


@router.post("/jobs/{job_id}/cancel", dependencies=[Depends(verify_csrf)])
async def cancel_job(
    request: Request,
    job_id: UUID,
    _: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> Response:
    job = await _job_or_404(session, job_id)
    try:
        await cancel_queued_job(session, job)
    except CancelConflict as exc:
        raise UiError(409, str(exc)) from None
    return _job_redirect(request, job_id)


def _base_url_error(base_url: str) -> str | None:
    if not base_url:
        return None
    if len(base_url) > 500 or any(ch.isspace() for ch in base_url):
        return "Enter a URL without spaces."
    if not base_url.startswith(("https://", "http://")):
        return "Base URL must start with https://."
    return None


def _ai_key_error(api_key: str, saved: bool) -> str | None:
    if not api_key:
        return None if saved else "An API key is required the first time you save."
    if len(api_key) < 8 or any(ch.isspace() for ch in api_key):
        return "Enter the provider API key."
    return None


async def _ai_context(request: Request, session: AsyncSession) -> dict:
    settings = request.app.state.settings
    models = await list_llm_configs(session)
    try:
        current = await resolve_llm_config(session, settings, request.app.state.secret_box)
        source, model, base_url = current.source, current.model, current.base_url or ""
    except LLMConfigError:
        active = next((m for m in models if m.is_active), None)
        source = "saved"
        model = active.model if active else settings.llm_model
        base_url = (active.base_url or "") if active else ""
    return {
        "models": models,
        "env_model": settings.llm_model,
        "source": source,
        "model": model,
        "base_url": base_url,
        "field_errors": {},
        "add_errors": {},
        "add_values": {},
        "saved": False,
        "notice": None,
    }


_AI_NOTICES = {
    "saved": "Settings saved.",
    "added": "Model added.",
    "activated": "Model activated. New fixes use it from now on.",
    "deleted": "Model deleted.",
    "tested": "Connection test finished.",
}


def _ai_form_errors(model: str, api_key: str, base_url: str, has_key: bool) -> dict[str, str]:
    errors: dict[str, str] = {}
    if MODEL_RE.fullmatch(model) is None:
        errors["model"] = "Use provider:model, for example openai:openrouter/free."
    key_error = _ai_key_error(api_key, has_key)
    if key_error:
        errors["api_key"] = key_error
    url_error = _base_url_error(base_url)
    if url_error:
        errors["base_url"] = url_error
    return errors


@router.get("/ai", response_class=HTMLResponse)
async def ai_page(
    request: Request,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    ctx = await _ai_context(request, session)
    flag = next((k for k in _AI_NOTICES if request.query_params.get(k) == "1"), None)
    ctx["saved"] = flag == "saved"
    ctx["notice"] = _AI_NOTICES.get(flag) if flag else None
    return await render(request, "ai.html", user=user, **ctx)


def _ai_fields(form) -> tuple[str, str, str]:
    return (
        str(form.get("model") or "").strip(),
        str(form.get("api_key") or "").strip(),
        str(form.get("base_url") or "").strip().rstrip("/"),
    )


@router.post("/ai", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
async def ai_save(
    request: Request,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    """Edit the active model (or create the first one)."""
    model, api_key, base_url = _ai_fields(await request.form())
    ctx = await _ai_context(request, session)
    errors = _ai_form_errors(model, api_key, base_url, ctx["source"] == "saved")
    if errors:
        ctx.update(model=model, base_url=base_url, field_errors=errors)
        return await render(request, "ai.html", user=user, **ctx)
    await save_llm_config(
        session, request.app.state.secret_box, model, api_key or None, base_url or None
    )
    return RedirectResponse("/app/ai?saved=1", status_code=303)


@router.post("/ai/models", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
async def ai_add_model(
    request: Request,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    form = await request.form()
    model, api_key, base_url = _ai_fields(form)
    activate = form.get("activate") == "1"
    errors = _ai_form_errors(model, api_key, base_url, False)
    if errors:
        ctx = await _ai_context(request, session)
        ctx.update(
            add_errors=errors,
            add_values={"model": model, "base_url": base_url, "activate": activate},
        )
        return await render(request, "ai.html", user=user, **ctx)
    await add_llm_config(
        session, request.app.state.secret_box, model, api_key, base_url or None, activate=activate
    )
    return RedirectResponse("/app/ai?added=1", status_code=303)


@router.post("/ai/models/{config_id}/activate", dependencies=[Depends(verify_csrf)])
async def ai_activate_model(
    config_id: int,
    _: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    if not await activate_llm_config(session, config_id):
        raise UiError(404, "Model not found.")
    return RedirectResponse("/app/ai?activated=1", status_code=303)


@router.post("/ai/models/{config_id}/test", dependencies=[Depends(verify_csrf)])
async def ai_test_model(
    request: Request,
    config_id: int,
    _: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    factory = getattr(request.app.state, "llm_test_factory", None)
    if await check_llm_config(session, request.app.state.secret_box, config_id, factory) is None:
        raise UiError(404, "Model not found.")
    return RedirectResponse("/app/ai?tested=1", status_code=303)


@router.post("/ai/models/{config_id}/delete", dependencies=[Depends(verify_csrf)])
async def ai_delete_model(
    config_id: int,
    _: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse:
    if not await delete_llm_config(session, config_id):
        raise UiError(409, "Only an inactive model can be deleted. Activate another model first.")
    return RedirectResponse("/app/ai?deleted=1", status_code=303)


@router.get("/docs", response_class=HTMLResponse)
async def docs_page(
    request: Request,
    user: User = Depends(ui_user),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    projects = (await session.execute(select(Project).order_by(Project.name))).scalars()
    return await render(
        request,
        "docs.html",
        user=user,
        base_url=request.app.state.settings.public_base_url.rstrip("/"),
        projects=[{"name": p.name, "repo": p.repo_full_name, "url": ingest_url(request, p)} for p in projects],
    )


@router.get("/github", response_class=HTMLResponse)
async def github_page(
    request: Request,
    user: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    cfg, install_url = await _public_app(request)
    rows = (
        await session.execute(select(GitHubInstallation).order_by(GitHubInstallation.id))
    ).scalars()
    return await render(
        request,
        "github.html",
        user=user,
        cfg=cfg,
        install_url=install_url,
        installations=list(rows),
    )


@router.post("/github/sync", response_class=HTMLResponse, dependencies=[Depends(verify_csrf)])
async def github_sync(
    request: Request,
    _: User = Depends(ui_admin),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    try:
        installations = await sync_installation_rows(request.app.state.github, session)
    except SyncError:
        raise UiError(502, PROVIDER_ERROR) from None
    return await render(request, "partials/installations_table.html", installations=installations)
