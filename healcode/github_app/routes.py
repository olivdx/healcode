"""Web setup flow (GitHub App manifest) and installation tracking."""

import hmac
import json
import logging
import re
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import jwt
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.auth.deps import _extract_token, require_admin
from healcode.auth.github_oauth import _secure
from healcode.auth.tokens import ALGORITHM, InvalidSession, decode_session_token
from healcode.config import Settings
from healcode.db.models import GitHubInstallation, Role, User
from healcode.db.session import get_session
from healcode.github_app.config import AppConfigError, resolve_app_config, save_app_config
from healcode.github_app.manifest import build_manifest, convert_manifest_code
from healcode.gitops.provider import ProviderError
from healcode.web.templating import render

logger = logging.getLogger(__name__)

SETUP_COOKIE = "hc_setup"
STATE_COOKIE = "hc_setup_state"
SETUP_TTL = timedelta(minutes=30)
STATE_TTL_SECONDS = 600
_NAME_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

router = APIRouter()


def _settings(request: Request) -> Settings:
    return request.app.state.settings


def _issue_setup_token(settings: Settings) -> str:
    exp = datetime.now(timezone.utc) + SETUP_TTL
    return jwt.encode({"purpose": "setup", "exp": exp}, settings.jwt_secret, algorithm=ALGORITHM)


def _has_setup_cookie(request: Request) -> bool:
    token = request.cookies.get(SETUP_COOKIE)
    if not token:
        return False
    try:
        claims = jwt.decode(
            token,
            _settings(request).jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp"]},
        )
    except jwt.PyJWTError:
        return False
    return claims.get("purpose") == "setup"


async def _is_configured(request: Request, session: AsyncSession) -> bool:
    """True when an app config exists. An unreadable stored config counts as configured."""
    try:
        cfg = await resolve_app_config(
            session, _settings(request), request.app.state.secret_box
        )
    except AppConfigError:
        return True
    return cfg is not None


async def _require_setup_open(request: Request, session: AsyncSession) -> None:
    if not _settings(request).setup_token or await _is_configured(request, session):
        raise HTTPException(status_code=404, detail="not found")


@router.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request, session: AsyncSession = Depends(get_session)):
    await _require_setup_open(request, session)
    settings = _settings(request)
    if not _has_setup_cookie(request):
        return await render(request, "setup.html")
    state = secrets.token_urlsafe(32)
    org = settings.allowed_github_org
    response = await render(
        request,
        "setup.html",
        org=org,
        manifest_json=json.dumps(build_manifest(settings)),
        github_action=(
            f"https://github.com/organizations/{quote(org, safe='')}/settings/apps/new"
            f"?state={state}"
        ),
    )
    response.set_cookie(
        STATE_COOKIE,
        state,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_secure(settings),
    )
    return response


@router.post("/setup/token")
async def setup_token(
    request: Request,
    token: str = Form(...),
    session: AsyncSession = Depends(get_session),
):
    await _require_setup_open(request, session)
    settings = _settings(request)
    if not hmac.compare_digest(token.encode(), settings.setup_token.encode()):
        return await render(
            request,
            "setup.html",
            status_code=403,
            error="Incorrect setup token. Check the SETUP_TOKEN value in .env.",
        )
    response = RedirectResponse("/setup", status_code=303)
    response.set_cookie(
        SETUP_COOKIE,
        _issue_setup_token(settings),
        max_age=int(SETUP_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=_secure(settings),
    )
    return response


@router.get("/setup/github/callback")
async def setup_callback(
    request: Request,
    code: str,
    state: str,
    session: AsyncSession = Depends(get_session),
):
    await _require_setup_open(request, session)
    if not _has_setup_cookie(request):
        raise HTTPException(status_code=403, detail="setup session required")
    expected = request.cookies.get(STATE_COOKIE)
    if not expected or not hmac.compare_digest(expected.encode(), state.encode()):
        raise HTTPException(status_code=400, detail="invalid state")
    try:
        cfg, webhook_secret = await convert_manifest_code(request.app.state.http, code)
    except ProviderError as exc:
        if exc.message == "invalid manifest code":
            raise HTTPException(status_code=400, detail="invalid code") from None
        logger.warning("manifest conversion failed (status=%s)", exc.status)
        raise HTTPException(status_code=502, detail="github app creation failed") from None
    # Re-check right before saving, then insert-only so a concurrent callback cannot overwrite.
    if await _is_configured(request, session):
        raise HTTPException(status_code=409, detail="already configured")
    try:
        await save_app_config(
            session, request.app.state.secret_box, cfg, webhook_secret, overwrite=False
        )
    except (IntegrityError, AppConfigError):
        await session.rollback()
        raise HTTPException(status_code=409, detail="already configured") from None
    request.app.state.github.invalidate()
    response = RedirectResponse(
        f"https://github.com/apps/{cfg.slug}/installations/new", status_code=303
    )
    response.delete_cookie(STATE_COOKIE)
    return response


async def _optional_admin(request: Request, session: AsyncSession) -> User | None:
    """Session user (cookie or Bearer) if valid; None instead of raising 401."""
    token = _extract_token(request)
    if token is None:
        return None
    try:
        user_id = decode_session_token(token, _settings(request))
    except InvalidSession:
        return None
    return await session.get(User, user_id)


def _suspended(info: dict) -> bool:
    return bool(info.get("suspended_at"))


def _account(info: dict) -> tuple[str, str]:
    account = info.get("account")
    if not isinstance(account, dict):
        raise ProviderError(None, "malformed installation")
    login, kind = account.get("login"), account.get("type")
    if not isinstance(login, str) or not login or not isinstance(kind, str):
        raise ProviderError(None, "malformed installation")
    return login, kind


async def _upsert_installation(session: AsyncSession, installation_id: int, info: dict) -> None:
    login, kind = _account(info)
    row = await session.get(GitHubInstallation, installation_id)
    if row is None:
        row = GitHubInstallation(id=installation_id)
        session.add(row)
    row.account_login = login
    row.account_type = kind
    row.suspended = _suspended(info)


@router.get("/github/installed")
async def github_installed(
    request: Request,
    installation_id: int | None = None,
    setup_action: str | None = None,
    session: AsyncSession = Depends(get_session),
):
    in_setup = _has_setup_cookie(request)
    if not in_setup:
        user = await _optional_admin(request, session)
        if user is None:
            return await render(
                request,
                "error.html",
                status_code=401,
                message=(
                    "Your session has expired. Sign in again at /app/login; "
                    "if the App is already installed, click \"Sync\" on the /app/github page "
                    "to record the installation."
                ),
                login_link=True,
            )
        if user.role != Role.admin:
            raise HTTPException(status_code=403, detail="admin only")
    if installation_id is None:
        return await render(
            request,
            "error.html",
            status_code=400,
            message=(
                "GitHub did not return an installation_id"
                + (" (setup_action=request: the install request is pending approval)" if setup_action == "request" else "")
                + ". An org owner needs to approve the GitHub App install request; "
                "then click \"Sync\" on the /app/github page."
            ),
        )
    try:
        info = await request.app.state.github.get_installation(installation_id)
        login, _ = _account(info)
    except ProviderError:
        raise HTTPException(status_code=400, detail="installation could not be verified") from None
    if login.lower() != _settings(request).allowed_github_org.lower():
        raise HTTPException(status_code=400, detail="installation is not on the allowed org")
    await _upsert_installation(session, installation_id, info)
    await session.commit()
    if in_setup:
        response = await render(request, "setup_done.html", account_login=login)
        response.delete_cookie(SETUP_COOKIE)
        return response
    return RedirectResponse("/app/github", status_code=303)


def _installation_json(row: GitHubInstallation) -> dict:
    return {
        "id": row.id,
        "account_login": row.account_login,
        "account_type": row.account_type,
        "suspended": row.suspended,
    }


@router.get("/github/installations")
async def list_installations(
    _: User = Depends(require_admin), session: AsyncSession = Depends(get_session)
) -> list[dict]:
    rows = (
        await session.execute(select(GitHubInstallation).order_by(GitHubInstallation.id))
    ).scalars()
    return [_installation_json(r) for r in rows]


class SyncError(Exception):
    """Syncing installations from GitHub failed."""


async def _list_installation_rows(session: AsyncSession) -> list[dict]:
    rows = (
        await session.execute(select(GitHubInstallation).order_by(GitHubInstallation.id))
    ).scalars()
    return [_installation_json(r) for r in rows]


async def sync_installation_rows(github, session: AsyncSession) -> list[dict]:
    """Upsert installations from GitHub, marking unseen ones suspended. Raises SyncError."""
    try:
        remote = await github.list_installations()
        seen: set[int] = set()
        for info in remote:
            installation_id = int(info["id"])
            await _upsert_installation(session, installation_id, info)
            seen.add(installation_id)
    except (ProviderError, KeyError, TypeError, ValueError):
        await session.rollback()
        raise SyncError from None
    for row in (await session.execute(select(GitHubInstallation))).scalars():
        if row.id not in seen:
            row.suspended = True
    await session.commit()
    return await _list_installation_rows(session)


@router.post("/github/installations/sync")
async def sync_installations(
    request: Request,
    _: User = Depends(require_admin),
    session: AsyncSession = Depends(get_session),
) -> list[dict]:
    try:
        return await sync_installation_rows(request.app.state.github, session)
    except SyncError:
        raise HTTPException(status_code=502, detail="github request failed") from None


async def _github_call(coro) -> object:
    try:
        return await coro
    except ProviderError:
        raise HTTPException(status_code=502, detail="github request failed") from None


@router.get("/github/installations/{installation_id}/repos")
async def installation_repos(
    request: Request, installation_id: int, _: User = Depends(require_admin)
) -> list[str]:
    return await _github_call(
        request.app.state.github.list_installation_repos(installation_id)
    )


@router.get("/github/installations/{installation_id}/repos/{owner}/{repo}/branches")
async def installation_branches(
    request: Request,
    installation_id: int,
    owner: str,
    repo: str,
    _: User = Depends(require_admin),
) -> list[str]:
    if not _NAME_RE.match(owner) or not _NAME_RE.match(repo):
        raise HTTPException(status_code=400, detail="invalid repository name")
    return await _github_call(
        request.app.state.github.list_branches(installation_id, f"{owner}/{repo}")
    )
