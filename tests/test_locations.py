import asyncio
from uuid import uuid4

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import event

from app.core.security import create_access_token
from app.db.session import engine
from app.services import locations


async def test_ping_updates_position_and_last_seen():
    rider_id = str(uuid4())
    await locations.record_ping(rider_id, 28.6, 77.2, now=1000)
    client = locations.get_redis_client()
    position = (await client.geopos(locations.GEO_KEY, rider_id))[0]
    assert position[0] == pytest.approx(77.2, abs=0.00001)
    assert position[1] == pytest.approx(28.6, abs=0.00001)
    assert await client.zscore(locations.LASTSEEN_KEY, rider_id) == 1000

    await locations.record_ping(rider_id, 28.7, 77.3, now=1005)
    position = (await client.geopos(locations.GEO_KEY, rider_id))[0]
    assert position[0] == pytest.approx(77.3, abs=0.00001)
    assert position[1] == pytest.approx(28.7, abs=0.00001)
    assert await client.zscore(locations.LASTSEEN_KEY, rider_id) == 1005


async def test_growing_window_finds_three_online_after_sixty_stale_riders(
    db_session,
):
    for index in range(60):
        await locations.record_ping(
            f"stale-{index}",
            0,
            0.001 * (index + 1),
            now=1000,
        )
    for index in range(3):
        await locations.record_ping(
            f"online-{index}",
            0,
            0.01 * (index + 1),
            now=2000,
        )

    matches = await locations.nearest_online_riders(
        0,
        0,
        5000,
        3,
        now=2000,
    )
    assert {rider_id for rider_id, _ in matches} == {
        "online-0",
        "online-1",
        "online-2",
    }
    from app.services.dispatch import assert_dispatch_invariants

    await assert_dispatch_invariants(db_session)


async def test_nearest_online_radius_distance_and_limit():
    origin = str(uuid4())
    close = str(uuid4())
    far = str(uuid4())
    outside = str(uuid4())
    await locations.record_ping(origin, 0, 0, now=2000)
    await locations.record_ping(close, 0, 0.001, now=2000)
    await locations.record_ping(far, 0, 0.002, now=2000)
    await locations.record_ping(outside, 0, 0.02, now=2000)

    matches = await locations.nearest_online_riders(0, 0, 1000, 2, now=2000)
    assert [rider_id for rider_id, _ in matches] == [origin, close]
    assert matches[0][1] <= matches[1][1]
    assert all(distance <= 1000 for _, distance in matches)


async def test_stale_locations_are_filtered_and_swept():
    rider_id = str(uuid4())
    await locations.record_ping(rider_id, 10, 10, now=1000)
    assert not await locations.is_online(rider_id, now=1061)
    assert await locations.nearest_online_riders(10, 10, 1000, 10, now=1061) == []

    removed = await locations.sweep_offline(now=1061)
    assert removed == 1
    client = locations.get_redis_client()
    assert await client.zscore(locations.LASTSEEN_KEY, rider_id) is None
    assert await client.geopos(locations.GEO_KEY, rider_id) == [None]

    await locations.record_ping(rider_id, 10, 10, now=1062)
    assert await locations.is_online(rider_id, now=1062)
    assert (await locations.nearest_online_riders(10, 10, 1000, 10, now=1062))[0][0] == rider_id


async def test_location_auth_validation_aliases_and_no_database_queries(client, monkeypatch):
    rider_id = str(uuid4())
    other_id = str(uuid4())
    rider_token = create_access_token(rider_id, "rider")
    customer_token = create_access_token(other_id, "customer")
    admin_token = create_access_token(other_id, "admin")
    statement_count = 0

    def count_statement(*args):
        nonlocal statement_count
        statement_count += 1

    event.listen(engine.sync_engine, "before_cursor_execute", count_statement)
    try:
        forbidden = await client.post(
            f"/api/riders/{other_id}/location",
            headers={"Authorization": f"Bearer {rider_token}"},
            json={"lat": 1, "lng": 2},
        )
        assert forbidden.status_code == 403
        customer = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {customer_token}"},
            json={"lat": 1, "lng": 2},
        )
        assert customer.status_code == 403
        invalid = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {rider_token}"},
            json={"lat": 91, "lng": 2},
        )
        assert invalid.status_code == 422
        alias = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {rider_token}"},
            json={"latitude": 1, "longitude": 2, "extra": "ignored"},
        )
        assert alias.status_code == 200
        assert alias.json()["rider_id"] == rider_id
        preferred = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {rider_token}"},
            json={"lat": 3, "lng": 4, "latitude": 91, "longitude": 92},
        )
        assert preferred.status_code == 200
        assert preferred.json()["lat"] == 3
        assert preferred.json()["lng"] == 4
        admin = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {admin_token}"},
            json={"lat": 1, "lng": 2},
        )
        assert admin.status_code == 200
        malformed = await client.post(
            "/api/riders/not-a-uuid/location",
            headers={"Authorization": "Bearer admin"},
            json={"lat": 1, "lng": 2},
        )
        assert malformed.status_code == 404
        assert statement_count == 0
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count_statement)


async def test_two_hundred_riders_send_concurrent_pings(client):
    rider_ids = [str(uuid4()) for _ in range(200)]

    async def send_three(rider_id):
        token = create_access_token(rider_id, "rider")
        responses = await asyncio.gather(
            *[
                client.post(
                    f"/api/riders/{rider_id}/location",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"lat": 28.6 + offset / 100000, "lng": 77.2},
                )
                for offset in range(3)
            ]
        )
        return responses

    groups = await asyncio.gather(*[send_three(rider_id) for rider_id in rider_ids])
    assert all(response.status_code == 200 for responses in groups for response in responses)
    online = await asyncio.gather(*[locations.is_online(rider_id) for rider_id in rider_ids])
    assert all(online)


async def test_redis_connection_failure_returns_service_unavailable(
    client,
    monkeypatch,
):
    class FailedPipeline:
        async def __aenter__(self):
            raise RedisConnectionError("unreachable")

        async def __aexit__(self, *args):
            return False

    class FailedClient:
        def pipeline(self, transaction=True):
            del transaction
            return FailedPipeline()

    monkeypatch.setattr(locations, "get_redis_client", lambda: FailedClient())
    rider_id = str(uuid4())
    token = create_access_token(rider_id, "rider")
    response = await client.post(
        f"/api/riders/{rider_id}/location",
        headers={"Authorization": f"Bearer {token}"},
        json={"lat": 1, "lng": 2},
    )
    assert response.status_code == 503
    assert response.json() == {
        "error": {
            "code": "SERVICE_UNAVAILABLE",
            "message": "Location service is unavailable",
            "details": None,
        }
    }


async def test_nonfinite_coordinates_are_rejected(client):
    rider_id = str(uuid4())
    token = create_access_token(rider_id, "rider")
    response = await client.post(
        f"/api/riders/{rider_id}/location",
        headers={"Authorization": f"Bearer {token}"},
        content=b'{"lat":NaN,"lng":2}',
    )
    assert response.status_code == 422
