from datetime import datetime, timezone
from uuid import UUID

import jwt
from fastapi import APIRouter, Header
from redis.exceptions import RedisError

from app.core.errors import AppError
from app.core.security import decode_access_token
from app.schemas.location import LocationPingRequest
from app.services.broker import broker, rider_topic
from app.services.locations import record_ping

router = APIRouter(prefix="/api/riders", tags=["riders"])


@router.post("/{rider_id}/location")
async def update_location(
    rider_id: str,
    body: LocationPingRequest,
    authorization: str | None = Header(default=None, alias="Authorization"),
) -> dict[str, str | float]:
    try:
        UUID(rider_id)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "RIDER_NOT_FOUND", "Rider not found") from None
    if not authorization or not authorization.startswith("Bearer "):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required")
    try:
        claims = decode_access_token(authorization[7:].strip())
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required") from None

    # Checking signed role and subject claims prevents rider spoofing without a DB lookup per ping.
    role = claims.get("role")
    if role not in {"rider", "admin"}:
        raise AppError(403, "FORBIDDEN", "Forbidden")
    if role == "rider" and claims.get("sub") != rider_id:
        raise AppError(403, "FORBIDDEN", "Forbidden")

    try:
        updated_at = await record_ping(rider_id, body.lat, body.lng)
    except RedisError:
        raise AppError(503, "SERVICE_UNAVAILABLE", "Location service is unavailable") from None
    location = {
        "rider_id": rider_id,
        "lat": body.lat,
        "lng": body.lng,
        "updated_at": datetime.fromtimestamp(updated_at, timezone.utc).isoformat(),
    }
    broker.publish(rider_topic(rider_id), "location", location)
    return {
        **location,
    }
