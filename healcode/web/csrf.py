"""CSRF protection for cookie-authenticated requests.

The token is ``hmac_sha256(jwt_secret, "csrf:" + session_token)`` (hex). Requests without the
session cookie (pure Bearer clients) are exempt; if the cookie is present the token is required
regardless of any Authorization header, because the cookie wins in `current_user`.
"""

import hashlib
import hmac
import json
from http.cookies import CookieError, SimpleCookie

from fastapi import Request
from starlette.types import ASGIApp, Receive, Scope, Send

from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import InvalidSession, decode_session_token
from healcode.config import Settings
from healcode.web.errors import UiError, UiRedirect

CSRF_HEADER = "X-CSRF-Token"
CSRF_FIELD = "csrf_token"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# /app/* is enforced per-route by `verify_csrf` (it can read form fields); ingest uses its
# own key; the OAuth callback and /setup carry their own state tokens.
EXEMPT_PREFIXES = ("/app/", "/ingest/", "/setup/")
EXEMPT_PATHS = ("/app", "/setup", "/auth/github/callback")


def csrf_token_for(session_token: str, settings: Settings) -> str:
    return hmac.new(
        settings.jwt_secret.encode(), f"csrf:{session_token}".encode(), hashlib.sha256
    ).hexdigest()


def _matches(supplied: str | None, session_token: str | None, settings: Settings) -> bool:
    if not supplied or not session_token:
        return False
    expected = csrf_token_for(session_token, settings)
    return hmac.compare_digest(supplied.encode(), expected.encode())


async def verify_csrf(request: Request) -> None:
    """Dependency: token from header `X-CSRF-Token` or form field `csrf_token` must match."""
    settings: Settings = request.app.state.settings
    session_token = request.cookies.get(SESSION_COOKIE)
    supplied = request.headers.get(CSRF_HEADER)
    if session_token is None:
        raise UiRedirect()
    try:
        decode_session_token(session_token, settings)
    except InvalidSession:
        raise UiRedirect() from None
    if not supplied:
        form = await request.form()
        value = form.get(CSRF_FIELD)
        supplied = value if isinstance(value, str) else None
    if not _matches(supplied, session_token, settings):
        raise UiError(403, "Phiên làm việc không hợp lệ (CSRF). Hãy tải lại trang và thử lại.")


def _is_exempt(path: str) -> bool:
    return path in EXEMPT_PATHS or path.startswith(EXEMPT_PREFIXES)


def _parse_cookies(header: str) -> dict[str, str]:
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(header)
    except CookieError:
        return {}
    return {k: m.value for k, m in jar.items()}


class CookieApiCsrfMiddleware:
    """Requires a matching `X-CSRF-Token` header on cookie-authenticated unsafe requests."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] in SAFE_METHODS or _is_exempt(scope["path"]):
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        session_token = _parse_cookies(headers.get("cookie", "")).get(SESSION_COOKIE)
        if session_token is None:  # pure Bearer / unauthenticated: nothing for a browser to ride
            await self.app(scope, receive, send)
            return
        settings: Settings = scope["app"].state.settings
        if _matches(headers.get(CSRF_HEADER.lower()), session_token, settings):
            await self.app(scope, receive, send)
            return
        body = json.dumps({"detail": "invalid csrf token"}).encode()
        await send(
            {
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
