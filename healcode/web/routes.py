"""Server-rendered UI routes under /app."""

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.github_oauth import _app_config_or_503, _secure
from healcode.db.models import User
from healcode.web.csrf import verify_csrf
from healcode.web.deps import LOGIN_PATH, ui_user
from healcode.web.templating import render

router = APIRouter(prefix="/app")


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
async def dashboard(request: Request, user: User = Depends(ui_user)) -> HTMLResponse:
    # Placeholder: replaced by the project dashboard in Task 7.
    return await render(request, "dashboard.html", user=user)
