import asyncio
import logging
from datetime import datetime, timezone
from typing import TypeAlias

from redis.asyncio import BlockingConnectionPool, Redis
from redis.exceptions import RedisError

from app.core.config import get_settings

logger = logging.getLogger(__name__)

GEO_KEY = "riders:geo"
LASTSEEN_KEY = "riders:lastseen"
NowValue: TypeAlias = datetime | float | int | None

_redis_pool: BlockingConnectionPool | None = None
_redis_client: Redis | None = None


def get_redis_client() -> Redis:
    global _redis_pool, _redis_client
    if _redis_client is None:
        settings = get_settings()
        # Cap Redis connections and block briefly on bursts to stay under the 50-connection limit.
        _redis_pool = BlockingConnectionPool.from_url(
            settings.REDIS_URL,
            max_connections=settings.REDIS_MAX_CONNECTIONS,
            timeout=5,
            decode_responses=True,
        )
        _redis_client = Redis(connection_pool=_redis_pool)
    return _redis_client


async def close_redis_client() -> None:
    global _redis_pool, _redis_client
    if _redis_client is not None:
        await _redis_client.aclose()
        _redis_client = None
    if _redis_pool is not None:
        await _redis_pool.disconnect()
        _redis_pool = None


def current_timestamp(now: NowValue = None) -> float:
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware")
        return now.timestamp()
    return float(now)


async def record_ping(
    rider_id: str,
    lat: float,
    lng: float,
    now: NowValue = None,
) -> float:
    timestamp = current_timestamp(now)
    client = get_redis_client()
    # A transaction keeps the coordinates and liveness timestamp in sync while
    # the pipelined commands still use one Redis network round trip.
    async with client.pipeline(transaction=True) as pipeline:
        pipeline.geoadd(GEO_KEY, [lng, lat, rider_id])
        pipeline.zadd(LASTSEEN_KEY, {rider_id: timestamp})
        await pipeline.execute()
    return timestamp


async def nearest_online_riders(
    lat: float,
    lng: float,
    radius_m: float,
    limit: int,
    now: NowValue = None,
) -> list[tuple[str, float]]:
    if limit <= 0:
        return []
    client = get_redis_client()
    cutoff = current_timestamp(now) - get_settings().LOCATION_OFFLINE_SECONDS
    # Grow candidate windows so stale Redis entries do not consume the result limit
    # before enough genuinely online riders have been counted.
    window = 50
    while True:
        matches = await client.geosearch(
            GEO_KEY,
            longitude=lng,
            latitude=lat,
            radius=radius_m,
            unit="m",
            withdist=True,
            sort="ASC",
            count=window,
        )
        if not matches:
            return []
        rider_ids = [str(member) for member, _ in matches]
        last_seen_values = await client.zmscore(LASTSEEN_KEY, rider_ids)
        online: list[tuple[str, float]] = []
        for (rider_id, distance), last_seen in zip(matches, last_seen_values, strict=True):
            if last_seen is not None and float(last_seen) >= cutoff:
                online.append((str(rider_id), float(distance)))
        if len(online) >= limit:
            return online[:limit]
        if len(matches) < window:
            return online[:limit]
        window *= 2


async def is_online(rider_id: str, now: NowValue = None) -> bool:
    last_seen = await get_redis_client().zscore(LASTSEEN_KEY, rider_id)
    if last_seen is None:
        return False
    cutoff = current_timestamp(now) - get_settings().LOCATION_OFFLINE_SECONDS
    return float(last_seen) >= cutoff


async def get_location(rider_id: str) -> dict[str, float | str] | None:
    client = get_redis_client()
    async with client.pipeline(transaction=False) as pipeline:
        pipeline.geopos(GEO_KEY, rider_id)
        pipeline.zscore(LASTSEEN_KEY, rider_id)
        position, last_seen = await pipeline.execute()
    if not position or position[0] is None or last_seen is None:
        return None
    timestamp = float(last_seen)
    cutoff = current_timestamp() - get_settings().LOCATION_OFFLINE_SECONDS
    if timestamp < cutoff:
        return None
    longitude, latitude = map(float, position[0])
    return {
        "lat": latitude,
        "lng": longitude,
        "updated_at": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
    }


async def sweep_offline(now: NowValue = None) -> int:
    cutoff = current_timestamp(now) - get_settings().LOCATION_OFFLINE_SECONDS
    client = get_redis_client()
    stale_riders = await client.zrangebyscore(LASTSEEN_KEY, "-inf", f"({cutoff}")
    if not stale_riders:
        return 0
    # Recheck each score atomically so a rider's concurrent fresh ping cannot be
    # removed after the initial stale-member scan.
    script = """
    local removed = 0
    local cutoff = tonumber(ARGV[#ARGV])
    for index = 1, #ARGV - 1 do
        local rider_id = ARGV[index]
        local score = redis.call('ZSCORE', KEYS[1], rider_id)
        if score and tonumber(score) < cutoff then
            redis.call('ZREM', KEYS[1], rider_id)
            redis.call('ZREM', KEYS[2], rider_id)
            removed = removed + 1
        end
    end
    return removed
    """
    return int(await client.eval(script, 2, LASTSEEN_KEY, GEO_KEY, *stale_riders, cutoff))


async def run_offline_sweeper() -> None:
    interval = get_settings().SWEEP_INTERVAL_SECONDS
    while True:
        try:
            await sweep_offline()
        except RedisError as exc:
            logger.warning("Rider-location sweep failed: %s", exc)
        await asyncio.sleep(interval)
