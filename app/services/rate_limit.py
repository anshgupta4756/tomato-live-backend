import logging
import time

from fastapi import Request
from redis.exceptions import RedisError

from app.core.errors import AppError
from app.services.locations import get_redis_client

logger = logging.getLogger(__name__)


def client_ip_from_request(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


async def enforce_fixed_window_limit(scope: str, identifier: str, limit: int) -> None:
    """Enforce a Redis fixed-window per-minute rate limit, failing open if Redis errors."""
    if limit <= 0:
        return
    now = int(time.time())
    window_id = now // 60
    retry_after = max(1, 60 - (now % 60))
    key = f"ratelimit:{scope}:{identifier}:{window_id}"
    try:
        client = get_redis_client()
        count = await client.incr(key)
        if count == 1:
            await client.expire(key, 60)
    except RedisError:
        logger.warning("Rate limiter failed open for scope=%s due to Redis error", scope)
        return

    if count > limit:
        raise AppError(
            429,
            "RATE_LIMITED",
            "Too many requests",
            headers={"Retry-After": str(retry_after)},
        )
