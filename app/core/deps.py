from uuid import UUID

import jwt
from fastapi import Depends, Header
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import AppError
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.user import User


async def get_current_user(
    authorization: str | None = Header(default=None, alias="Authorization"),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required")
    token = authorization[7:].strip()
    try:
        payload = decode_access_token(token)
        user_id = UUID(payload["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required") from None
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if user is None:
        raise AppError(401, "UNAUTHENTICATED", "Authentication required")
    return user


def require_roles(*roles: str):
    async def guard(user: User = Depends(get_current_user)) -> User:  # noqa: B008
        if user.role not in roles:
            raise AppError(403, "FORBIDDEN", "Forbidden")
        return user

    return guard
