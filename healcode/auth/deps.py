from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from healcode.auth.tokens import InvalidSession, decode_session_token
from healcode.db.models import Role, User
from healcode.db.session import get_session

SESSION_COOKIE = "hc_session"


def _extract_token(request: Request) -> str | None:
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        return token
    header = request.headers.get("authorization", "")
    scheme, _, value = header.partition(" ")
    if scheme.lower() == "bearer" and value.strip():
        return value.strip()
    return None


async def current_user(
    request: Request, session: AsyncSession = Depends(get_session)
) -> User:
    token = _extract_token(request)
    if token is None:
        raise HTTPException(status_code=401, detail="not authenticated")
    try:
        user_id = decode_session_token(token, request.app.state.settings)
    except InvalidSession:
        raise HTTPException(status_code=401, detail="invalid session") from None
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="invalid session")
    return user


async def require_admin(user: User = Depends(current_user)) -> User:
    if user.role != Role.admin:
        raise HTTPException(status_code=403, detail="admin only")
    return user
