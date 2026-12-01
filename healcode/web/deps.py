"""Dependencies for server-rendered UI routes."""

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.auth.deps import SESSION_COOKIE
from healcode.auth.tokens import InvalidSession, decode_session_token
from healcode.db.models import Role, User
from healcode.db.session import get_session

LOGIN_PATH = "/app/login"


class UiRedirect(Exception):
    def __init__(self, location: str = LOGIN_PATH) -> None:
        self.location = location


class UiError(Exception):
    """Raised from UI dependencies/routes to render error.html with a status code."""

    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        self.message = message


async def ui_user(request: Request, session: AsyncSession = Depends(get_session)) -> User:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        raise UiRedirect()
    try:
        user_id = decode_session_token(token, request.app.state.settings)
    except InvalidSession:
        raise UiRedirect() from None
    user = await session.get(User, user_id)
    if user is None:
        raise UiRedirect()
    return user


async def ui_admin(user: User = Depends(ui_user)) -> User:
    if user.role != Role.admin:
        raise UiError(403, "Chỉ quản trị viên mới truy cập được trang này.")
    return user
