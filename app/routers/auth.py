from fastapi import APIRouter, Depends, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.core.security import create_access_token, hash_password, verify_password
from app.db.session import get_db
from app.models.user import RiderProfile, User
from app.schemas.auth import LoginRequest, RegisterRequest
from app.services.rate_limit import client_ip_from_request, enforce_fixed_window_limit

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    body: RegisterRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    await enforce_fixed_window_limit(
        "auth",
        client_ip_from_request(request),
        get_settings().AUTH_RATE_LIMIT_PER_MIN,
    )
    result = await db.execute(select(User).where(User.email == body.email))
    if result.scalar_one_or_none() is not None:
        raise AppError(409, "EMAIL_TAKEN", "Email already registered")

    user = User(
        role=body.role,
        email=body.email,
        password_hash=hash_password(body.password),
        display_name=body.display_name,
        lat=body.lat,
        lng=body.lng,
    )
    db.add(user)
    await db.flush()
    if body.role == "rider":
        db.add(RiderProfile(user_id=user.id, capacity=2, current_load=0))
    await db.commit()
    await db.refresh(user)
    return public_user(user)


@router.post("/login")
async def login(
    body: LoginRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    await enforce_fixed_window_limit(
        "auth",
        client_ip_from_request(request),
        get_settings().AUTH_RATE_LIMIT_PER_MIN,
    )
    result = await db.execute(select(User).where(User.email == body.email))
    user = result.scalar_one_or_none()
    if (
        user is None
        or not user.password_hash
        or not verify_password(body.password, user.password_hash)
    ):
        raise AppError(401, "INVALID_CREDENTIALS", "Invalid email or password")
    settings = get_settings()
    return {
        "access_token": create_access_token(str(user.id), user.role),
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    }


@router.get("/me")
async def me(user: User = Depends(get_current_user)) -> dict:  # noqa: B008
    return public_user(user)


def public_user(user: User) -> dict:
    return {
        "id": str(user.id),
        "role": user.role,
        "email": user.email,
        "display_name": user.display_name,
        "lat": user.lat,
        "lng": user.lng,
        "created_at": user.created_at.isoformat(),
    }
