"""Server-rendered UI routes under /app."""

import logging

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.api.projects import REPO_RE, ProjectCreate, create_project_record, ingest_url
from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.github_oauth import _app_config_or_503, _secure
from healcode.db.models import (
    ErrorGroup,
    FixJob,
    GitHubInstallation,
    GroupStatus,
    Project,
    User,
)
from healcode.db.session import get_session
from healcode.github_app.config import AppConfigError
from healcode.gitops.provider import ProviderError
from healcode.web.csrf import verify_csrf
from healcode.web.deps import LOGIN_PATH, ui_admin, ui_user
from healcode.web.templating import render

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/app")

PROVIDER_ERROR = "Không thể tải dữ liệu từ GitHub. Hãy thử lại sau."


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


async def _install_url(request: Request) -> str | None:
    try:
        cfg = await request.app.state.github.ensure_config()
    except (ProviderError, AppConfigError):
        return None
    return f"https://github.com/apps/{cfg.slug}/installations/new" if cfg.slug else None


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
    iid = await _allowed_installation_id(request, session, installation_id)
    if iid is None:
        return await render(request, "partials/repo_select.html", error="Installation không hợp lệ.")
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
        return await render(request, "partials/branch_select.html", error="Repo không hợp lệ.")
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
        return await reject("Installation không hợp lệ hoặc không được phép.")
    repo = form.get("repo", "")
    if not REPO_RE.match(repo):
        return await reject("Repo không hợp lệ.")
    branch = form.get("base_branch", "")
    try:
        data = ProjectCreate.model_validate(
            {
                "name": form.get("name") or repo.split("/")[1],
                "repo_full_name": repo,
                "github_installation_id": iid,
                "base_branch": branch,
                "mode": form.get("mode", "pr"),
            }
        )
    except ValidationError:
        return await reject("Dữ liệu không hợp lệ.")
    github = request.app.state.github
    try:
        if repo not in await github.list_installation_repos(iid):
            return await reject("Repo không thuộc installation đã chọn.")
        if branch not in await github.list_branches(iid, repo):
            return await reject("Branch không tồn tại trong repo.")
    except (ProviderError, AppConfigError):
        logger.warning("validating project against github failed", exc_info=True)
        return await reject(PROVIDER_ERROR)
    project, key = await create_project_record(session, data)
    return await render(
        request,
        "project_created.html",
        user=user,
        project=project,
        ingest_url=ingest_url(request, project),
        ingest_key=key,
    )
