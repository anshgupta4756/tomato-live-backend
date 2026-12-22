import math
import random
import uuid

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import create_access_token
from app.db.session import get_db
from app.models.user import RiderProfile, User

router = APIRouter(prefix="/api/eval", tags=["eval"])


class NearLocation(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    riders: int = Field(default=0, ge=0, le=1000)
    restaurants: int = Field(default=0, ge=0, le=1000)
    customers: int = Field(default=0, ge=0, le=1000)
    near: NearLocation
    rider_capacity: int = Field(default=2, ge=1, le=10)


def random_location(lat: float, lng: float, radius_km: float) -> tuple[float, float]:
    radius_deg = radius_km / 111.0
    distance = radius_deg * math.sqrt(random.random())
    angle = 2 * math.pi * random.random()
    lng_change = distance * math.cos(angle) / max(math.cos(math.radians(lat)), 0.01)
    return lat + distance * math.sin(angle), lng + lng_change


@router.post("/actors")
async def create_actors(
    body: EvalActorsRequest,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    settings = get_settings()
    if not settings.ENABLE_EVAL_HOOKS:
        raise AppError(404, "NOT_FOUND", "Not found")

    riders: list[dict] = []
    restaurants: list[dict] = []
    customers: list[dict] = []

    for _ in range(body.riders):
        lat, lng = random_location(body.near.lat, body.near.lng, 1.5)
        user = User(id=uuid.uuid4(), role="rider", display_name="Eval Rider", lat=lat, lng=lng)
        db.add(user)
        await db.flush()
        db.add(RiderProfile(user_id=user.id, capacity=body.rider_capacity, current_load=0))
        riders.append(
            {
                "id": str(user.id),
                "token": create_access_token(str(user.id), "rider", expires_minutes=7 * 24 * 60),
                "capacity": body.rider_capacity,
            }
        )
    for role, count, radius, target in (
        ("restaurant", body.restaurants, 1.0, restaurants),
        ("customer", body.customers, 3.0, customers),
    ):
        for _ in range(count):
            lat, lng = random_location(body.near.lat, body.near.lng, radius)
            user = User(
                id=uuid.uuid4(),
                role=role,
                display_name=f"Eval {role.title()}",
                lat=lat,
                lng=lng,
            )
            db.add(user)
            await db.flush()
            target.append(
                {
                    "id": str(user.id),
                    "token": create_access_token(str(user.id), role, expires_minutes=7 * 24 * 60),
                }
            )
    await db.commit()
    return {"riders": riders, "restaurants": restaurants, "customers": customers}
