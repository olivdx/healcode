"""Jinja2 rendering helper (autoescape is always on)."""

from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

from healcode.auth.deps import SESSION_COOKIE
from healcode.web.csrf import csrf_token_for

WEB_DIR = Path(__file__).parent
TEMPLATE_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=True)


def render(request: Request, name: str, status_code: int = 200, **ctx: object) -> HTMLResponse:
    session_token = request.cookies.get(SESSION_COOKIE)
    ctx.setdefault("user", None)
    ctx.setdefault(
        "csrf_token",
        csrf_token_for(session_token, request.app.state.settings) if session_token else "",
    )
    html = env.get_template(name).render(request=request, **ctx)
    return HTMLResponse(html, status_code=status_code)
