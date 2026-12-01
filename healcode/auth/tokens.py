from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt

from healcode.config import Settings

SESSION_TTL = timedelta(hours=12)
ALGORITHM = "HS256"


class InvalidSession(Exception):
    pass


def issue_session_token(user_id: UUID, settings: Settings) -> str:
    exp = datetime.now(timezone.utc) + SESSION_TTL
    return jwt.encode(
        {"sub": str(user_id), "exp": exp}, settings.jwt_secret, algorithm=ALGORITHM
    )


def decode_session_token(token: str, settings: Settings) -> UUID:
    try:
        claims = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[ALGORITHM],
            options={"require": ["exp", "sub"]},
        )
        return UUID(claims["sub"])
    except (jwt.PyJWTError, ValueError, TypeError) as exc:
        raise InvalidSession(str(exc)) from exc
