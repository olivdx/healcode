"""Jinja2 rendering helper (autoescape is always on)."""

import logging
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader

from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import InvalidSession, decode_session_token
from healcode.db.models import User
from healcode.web.csrf import csrf_token_for

logger = logging.getLogger(__name__)

WEB_DIR = Path(__file__).parent
TEMPLATE_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"

env = Environment(loader=FileSystemLoader(TEMPLATE_DIR), autoescape=True)


def safe_pr_url(url: object) -> bool:
    """True only for GitHub PR links that are safe to render as href."""
    return isinstance(url, str) and url.startswith("https://github.com/")


env.tests["safe_pr_url"] = safe_pr_url


async def _session_user(request: Request, session_token: str | None) -> User | None:
    factory = getattr(request.app.state, "session_factory", None)
    if not session_token or factory is None:
        return None
    try:
        user_id = decode_session_token(session_token, request.app.state.settings)
    except InvalidSession:
        return None
    try:
        async with factory() as session:
            return await session.get(User, user_id)
    except Exception:  # error pages must still render when the DB is unavailable
        logger.warning("could not resolve session user for page rendering", exc_info=True)
        return None


async def render(
    request: Request, name: str, status_code: int = 200, **ctx: object
) -> HTMLResponse:
    session_token = request.cookies.get(SESSION_COOKIE)
    if "user" not in ctx:
        ctx["user"] = await _session_user(request, session_token)
    ctx.setdefault(
        "csrf_token",
        csrf_token_for(session_token, request.app.state.settings) if session_token else "",
    )
    html = env.get_template(name).render(request=request, **ctx)
    return HTMLResponse(html, status_code=status_code)
