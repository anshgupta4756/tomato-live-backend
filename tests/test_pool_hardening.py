import asyncio
from uuid import uuid4

from redis.asyncio import BlockingConnectionPool

from app.core.config import Settings, get_settings
from app.core.security import create_access_token
from app.db.session import engine
from app.services import locations


def test_pool_config_defaults(monkeypatch):
    for key in ("REDIS_MAX_CONNECTIONS", "DB_POOL_SIZE", "DB_MAX_OVERFLOW"):
        monkeypatch.delenv(key, raising=False)
    defaults = Settings(_env_file=None)
    assert defaults.REDIS_MAX_CONNECTIONS == 30
    assert defaults.DB_POOL_SIZE == 10
    assert defaults.DB_MAX_OVERFLOW == 5

    assert engine.pool.size() == 10
    assert engine.pool._max_overflow == 5
    assert engine.pool._pre_ping is True


async def test_hundred_concurrent_location_pings_with_capped_redis_pool(client, monkeypatch):
    monkeypatch.setenv("REDIS_MAX_CONNECTIONS", "10")
    get_settings.cache_clear()
    await locations.close_redis_client()

    rider_id = str(uuid4())
    token = create_access_token(rider_id, "rider")

    try:
        async def ping(index: int):
            return await client.post(
                f"/api/riders/{rider_id}/location",
                json={"lat": 28.6 + index * 0.0001, "lng": 77.2 + index * 0.0001},
                headers={"Authorization": f"Bearer {token}"},
            )

        responses = await asyncio.gather(*(ping(i) for i in range(100)))
        assert all(response.status_code == 200 for response in responses)
        assert isinstance(locations._redis_pool, BlockingConnectionPool)
        assert locations._redis_pool.max_connections == 10
        assert locations._redis_pool.timeout == 5
    finally:
        await locations.close_redis_client()
        get_settings.cache_clear()
