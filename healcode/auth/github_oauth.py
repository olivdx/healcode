import hmac
import logging
import secrets
from contextlib import asynccontextmanager
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import SESSION_TTL, issue_session_token
from healcode.config import Settings
from healcode.db.models import Role, User
from healcode.db.session import get_session
from healcode.github_app.config import AppConfig, AppConfigError
from healcode.github_app.provider import current_app_config
from healcode.web.templating import render

logger = logging.getLogger(__name__)

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
API = "https://api.github.com"
STATE_COOKIE = "hc_oauth_state"
STATE_TTL_SECONDS = 600

router = APIRouter(prefix="/auth/github")


def _secure(settings: Settings) -> bool:
    return settings.public_base_url.startswith("https")


@asynccontextmanager
async def _client(request: Request):
    shared = getattr(request.app.state, "http", None)
    if shared is not None:
        yield shared
    else:
        async with httpx.AsyncClient(timeout=10.0) as c:
            yield c


async def _app_config_or_503(request: Request) -> AppConfig | HTMLResponse:
    try:
        cfg = await current_app_config(request)
    except AppConfigError:
        logger.warning("github app config unusable")
        return await render(request, "auth_unconfigured.html", status_code=503, broken=True)
    if cfg is None:
        return await render(request, "auth_unconfigured.html", status_code=503, broken=False)
    return cfg


@router.get("/login", response_model=None)
async def login(request: Request) -> RedirectResponse | HTMLResponse:
    settings: Settings = request.app.state.settings
    cfg = await _app_config_or_503(request)
    if isinstance(cfg, HTMLResponse):
        return cfg
    state = secrets.token_urlsafe(32)
    query = urlencode(
        {
            "client_id": cfg.client_id,
            "state": state,
            # GitHub Apps ignore scope; the legacy OAuth App env fallback needs it
            # for the org membership check.
            "scope": "read:org",
            "redirect_uri": f"{settings.public_base_url}/auth/github/callback",
        }
    )
    response = RedirectResponse(f"{AUTHORIZE_URL}?{query}")
    response.set_cookie(
        STATE_COOKIE,
        state,
        max_age=STATE_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_secure(settings),
    )
    return response


async def _fetch_github_identity(
    request: Request, settings: Settings, cfg: AppConfig, code: str
) -> tuple[int, str]:
    async with _client(request) as http:
        try:
            token_resp = await http.post(
                TOKEN_URL,
                data={
                    "client_id": cfg.client_id,
                    "client_secret": cfg.client_secret,
                    "code": code,
                    "redirect_uri": f"{settings.public_base_url}/auth/github/callback",
                },
                headers={"Accept": "application/json"},
            )
            token = token_resp.json().get("access_token") if token_resp.is_success else None
            if not token:
                raise HTTPException(status_code=401, detail="github authentication failed")
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
            }
            user_resp = await http.get(f"{API}/user", headers=headers)
            if not user_resp.is_success:
                raise HTTPException(status_code=401, detail="github authentication failed")
            profile = user_resp.json()
            mem_resp = await http.get(
                f"{API}/user/memberships/orgs/{settings.allowed_github_org}",
                headers=headers,
            )
        except (httpx.HTTPError, ValueError, AttributeError):
            logger.warning("github oauth exchange failed")
            raise HTTPException(status_code=401, detail="github authentication failed") from None
    if not mem_resp.is_success or mem_resp.json().get("state") != "active":
        raise HTTPException(status_code=403, detail="not an organization member")
    return int(profile["id"]), str(profile["login"])


@router.get("/callback", response_model=None)
async def callback(
    request: Request,
    code: str,
    state: str,
    session: AsyncSession = Depends(get_session),
) -> RedirectResponse | HTMLResponse:
    settings: Settings = request.app.state.settings
    cfg = await _app_config_or_503(request)
    if isinstance(cfg, HTMLResponse):
        return cfg
    expected = request.cookies.get(STATE_COOKIE)
    if not expected or not hmac.compare_digest(expected, state):
        raise HTTPException(status_code=400, detail="invalid state")

    try:
        github_id, login_name = await _fetch_github_identity(request, settings, cfg, code)
    except HTTPException as exc:
        if exc.status_code == 403:
            message = (
                f"You are not a member of the {settings.allowed_github_org} org, or the GitHub App "
                "is not installed on this org. Ask an org owner to check, then try again."
            )
        elif exc.status_code == 401:
            message = "GitHub sign-in failed. Please try again."
        else:
            raise
        response = await render(request, "error.html", status_code=exc.status_code, message=message)
        response.delete_cookie(STATE_COOKIE)
        return response

    admins = {name.lower() for name in settings.admin_github_logins}
    role = Role.admin if login_name.lower() in admins else Role.member
    user = (
        await session.execute(select(User).where(User.github_user_id == github_id))
    ).scalar_one_or_none()
    if user is None:
        user = User(github_user_id=github_id, login=login_name, role=role)
        session.add(user)
    else:
        user.login = login_name
        user.role = role
    await session.commit()

    response = RedirectResponse("/app")
    response.set_cookie(
        SESSION_COOKIE,
        issue_session_token(user.id, settings),
        max_age=int(SESSION_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=_secure(settings),
    )
    response.delete_cookie(STATE_COOKIE)
    return response
