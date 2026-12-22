import asyncio
import json
import socket
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
import uvicorn
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import create_access_token
from app.db.session import engine
from app.main import app
from app.models.dispatch import Offer
from app.models.order import Order
from app.models.user import RiderProfile, User
from app.services.broker import EventBroker, broker, order_topic, rider_topic
from app.services.eta import compute_eta, haversine_m
from app.services.locations import get_location, record_ping


def test_haversine_zero_distance_and_eta_statuses():
    assert haversine_m((12.0, 34.0), (12.0, 34.0)) == 0
    assert compute_eta("PLACED", None, (0, 0), (0, 0)) == {
        "eta_seconds": None,
        "distance_m": None,
    }
    assert compute_eta("READY", None, (0, 0), (0, 0))["eta_seconds"] is None
    assert compute_eta("PICKED_UP", None, None, (0, 0))["eta_seconds"] is None
    assert compute_eta("DELIVERED", None, None, None)["eta_seconds"] == 0
    assert compute_eta("CANCELLED", (0, 0), (0, 0), (0, 0))["eta_seconds"] is None
    ready = compute_eta("READY", (0, 0), (0, 0), (0, 0))
    picked_up = compute_eta("PICKED_UP", (0, 0), None, (0, 0))
    assert ready == {"eta_seconds": 0, "distance_m": 0}
    assert picked_up == {"eta_seconds": 0, "distance_m": 0}


def test_eta_decreases_when_rider_moves_toward_delivery_and_never_goes_negative():
    far = compute_eta("PICKED_UP", (0, 0), None, (0, 0.03))
    near = compute_eta("PICKED_UP", (0, 0.029), None, (0, 0.03))
    assert far["eta_seconds"] > near["eta_seconds"] >= 0
    assert compute_eta("PICKED_UP", (0, 0.03), None, (0, 0.03))["eta_seconds"] == 0


def test_broker_drops_oldest_location_but_preserves_status_events():
    local_broker = EventBroker()
    subscription = local_broker.subscribe("rider:test")
    local_broker.publish("rider:test", "status", {"number": 0})
    local_broker.publish("rider:test", "location", {"number": 1})
    for number in range(2, 100):
        local_broker.publish("rider:test", "status", {"number": number})
    local_broker.publish("rider:test", "status", {"number": 100})

    assert subscription.qsize() == 100
    assert [subscription.get_nowait().data["number"] for _ in range(100)] == [
        *range(0, 1),
        *range(2, 101),
    ]


def test_broker_keeps_critical_events_when_queue_is_full_and_does_not_block():
    local_broker = EventBroker()
    subscription = local_broker.subscribe("order:test")
    for number in range(101):
        local_broker.publish("order:test", "status", {"number": number})

    assert subscription.maxsize == 100
    assert subscription.qsize() == 100
    assert [subscription.get_nowait().data["number"] for _ in range(101)] == list(
        range(101)
    )
    assert local_broker.subscriber_count("order:test") == 1
    local_broker.unsubscribe("order:test", subscription)
    assert local_broker.subscriber_count("order:test") == 0


def test_broker_drops_new_location_when_full_of_critical_events():
    local_broker = EventBroker()
    subscription = local_broker.subscribe("rider:test")
    for number in range(100):
        local_broker.publish("rider:test", "status", {"number": number})
    local_broker.publish("rider:test", "location", {"number": 100})
    assert [subscription.get_nowait().event for _ in range(100)] == ["status"] * 100


async def test_get_location_reads_geo_and_last_seen():
    rider_id = str(uuid4())
    await record_ping(rider_id, 28.6139, 77.209)
    location = await get_location(rider_id)
    assert location is not None
    assert location["lat"] == pytest.approx(28.6139)
    assert location["lng"] == pytest.approx(77.209)
    assert isinstance(location["updated_at"], str)
    assert await get_location(str(uuid4())) is None


async def make_tracking_order(
    db: AsyncSession,
    *,
    status: str = "PLACED",
    assigned: bool = False,
) -> tuple[Order, User, User, User, User]:
    customer = User(role="customer", display_name="Tracking customer")
    other_customer = User(role="customer", display_name="Other customer")
    restaurant = User(role="restaurant", display_name="Tracking restaurant", lat=0, lng=0)
    rider = User(role="rider", display_name="Tracking rider", lat=0, lng=0)
    db.add_all([customer, other_customer, restaurant, rider])
    await db.flush()
    rider_id = rider.id if assigned else None
    order = Order(
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        rider_id=rider_id,
        status=status,
        payment_status="PAID",
        items=[],
        total=Decimal("20.00"),
        delivery_lat=0,
        delivery_lng=0.03,
    )
    db.add(order)
    await db.flush()
    if assigned:
        db.add(RiderProfile(user_id=rider.id, capacity=2, current_load=1))
        database_now = await db.scalar(select(func.now()))
        db.add(
            Offer(
                order_id=order.id,
                rider_id=rider.id,
                status="ACCEPTED",
                expires_at=database_now + timedelta(seconds=30),
            )
        )
    await db.commit()
    await db.refresh(order)
    return order, customer, other_customer, restaurant, rider


def token_for(user: User) -> str:
    return create_access_token(str(user.id), user.role)


async def next_sse_event(lines: AsyncIterator[str], timeout: float = 1.0) -> dict:
    async def read_event() -> dict:
        event_name = "message"
        data: str | None = None
        comment: str | None = None
        async for line in lines:
            if line.startswith("event: "):
                event_name = line[7:]
            elif line.startswith("data: "):
                data = line[6:]
            elif line.startswith(":"):
                comment = line[1:].strip()
            elif not line:
                if data is not None:
                    return {"event": event_name, "data": json.loads(data)}
                if comment is not None:
                    return {"event": "comment", "data": comment}
        raise AssertionError("SSE stream closed before the next event")

    return await asyncio.wait_for(read_event(), timeout=timeout)


@pytest.fixture
async def tcp_server() -> AsyncIterator[str]:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.setblocking(False)
    host, port = listener.getsockname()
    server = uvicorn.Server(
        uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off")
    )
    server_task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        async with asyncio.timeout(10):
            while not server.started:
                if server_task.done():
                    await server_task
                    raise RuntimeError("Uvicorn server exited before startup")
                await asyncio.sleep(0.01)
        yield f"http://{host}:{port}"
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(server_task, timeout=5)
        except TimeoutError:
            server.force_exit = True
            await server_task


async def test_sse_snapshot_and_ordered_status_events(client, db_session, tcp_server):
    order, customer, _, restaurant, _ = await make_tracking_order(db_session)
    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=2)) as stream_client:
        async with stream_client.stream(
            "GET",
            f"{tcp_server}/api/orders/{order.id}/track?token={token_for(customer)}",
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["cache-control"] == "no-cache"
            assert response.headers["x-accel-buffering"] == "no"
            assert response.headers["connection"] == "keep-alive"
            lines = response.aiter_lines()
            snapshot = await next_sse_event(lines)
            assert snapshot == {
                "event": "snapshot",
                "data": {
                    "order_id": str(order.id),
                    "status": "PLACED",
                    "rider_id": None,
                    "rider_location": None,
                    "eta_seconds": None,
                },
            }
            accepted = await client.post(
                f"/api/orders/{order.id}/status",
                headers={"Authorization": f"Bearer {token_for(restaurant)}"},
                json={"status": "ACCEPTED"},
            )
            ready = await client.post(
                f"/api/orders/{order.id}/status",
                headers={"Authorization": f"Bearer {token_for(restaurant)}"},
                json={"status": "READY"},
            )
            assert accepted.status_code == ready.status_code == 200
            assert (await next_sse_event(lines))["data"]["status"] == "ACCEPTED"
            assert (await next_sse_event(lines))["data"]["status"] == "READY"


async def test_sse_assignment_location_and_decreasing_eta(
    client, db_session, tcp_server
):
    order, customer, _, _, rider = await make_tracking_order(
        db_session, status="READY"
    )
    database_now = await db_session.scalar(select(func.now()))
    offer = Offer(
        order_id=order.id,
        rider_id=rider.id,
        status="PENDING",
        expires_at=database_now + timedelta(seconds=30),
    )
    db_session.add_all([RiderProfile(user_id=rider.id, capacity=2), offer])
    await db_session.commit()

    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=2)) as stream_client:
        async with stream_client.stream(
            "GET",
            f"{tcp_server}/api/orders/{order.id}/track",
            headers={"Authorization": f"Bearer {token_for(customer)}"},
        ) as response:
            lines = response.aiter_lines()
            assert (await next_sse_event(lines))["event"] == "snapshot"
            accepted = await client.post(
                f"/api/riders/{rider.id}/offers/{offer.id}/accept",
                headers={"Authorization": f"Bearer {token_for(rider)}"},
            )
            assert accepted.status_code == 200
            assigned = await next_sse_event(lines)
            assert assigned["event"] == "assigned"
            first_ping = await client.post(
                f"/api/riders/{rider.id}/location",
                headers={"Authorization": f"Bearer {token_for(rider)}"},
                json={"lat": 0, "lng": 0.02},
            )
            assert first_ping.status_code == 200
            far_location = await next_sse_event(lines, timeout=1)
            assert far_location["event"] == "location"
            closer_ping = await client.post(
                f"/api/riders/{rider.id}/location",
                headers={"Authorization": f"Bearer {token_for(rider)}"},
                json={"lat": 0, "lng": 0.001},
            )
            assert closer_ping.status_code == 200
            near_location = await next_sse_event(lines, timeout=1)
            assert near_location["event"] == "location"
            assert near_location["data"]["eta_seconds"] < far_location["data"]["eta_seconds"]
            assert near_location["data"]["distance_m"] < far_location["data"]["distance_m"]


async def test_sse_auth_permissions_and_unknown_order(client, db_session, tcp_server):
    order, customer, other_customer, _, _ = await make_tracking_order(db_session)
    async with httpx.AsyncClient(timeout=5) as stream_client:
        unauthenticated = await stream_client.get(
            f"{tcp_server}/api/orders/{order.id}/track"
        )
        forbidden = await stream_client.get(
            f"{tcp_server}/api/orders/{order.id}/track?token={token_for(other_customer)}"
        )
        unknown = await stream_client.get(
            f"{tcp_server}/api/orders/{uuid4()}/track?token={token_for(customer)}"
        )
    assert unauthenticated.status_code == 401
    assert forbidden.status_code == 403
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "ORDER_NOT_FOUND"


async def test_sse_all_related_roles_are_allowed(db_session, tcp_server):
    order, customer, _, restaurant, rider = await make_tracking_order(
        db_session, status="READY", assigned=True
    )
    admin = User(role="admin", display_name="Tracking admin")
    db_session.add(admin)
    await db_session.commit()
    actors = (customer, restaurant, rider, admin)

    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=2)) as stream_client:
        for actor in actors:
            async with stream_client.stream(
                "GET",
                f"{tcp_server}/api/orders/{order.id}/track",
                headers={"Authorization": f"Bearer {token_for(actor)}"},
            ) as response:
                assert response.status_code == 200
                assert (await next_sse_event(response.aiter_lines()))["event"] == "snapshot"


async def test_sse_ends_after_delivered_status(client, db_session, tcp_server):
    order, customer, _, _, rider = await make_tracking_order(
        db_session, status="READY", assigned=True
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=2)) as stream_client:
        async with stream_client.stream(
            "GET",
            f"{tcp_server}/api/orders/{order.id}/track",
            headers={"Authorization": f"Bearer {token_for(customer)}"},
        ) as response:
            lines = response.aiter_lines()
            await next_sse_event(lines)
            for status in ("PICKED_UP", "DELIVERED"):
                changed = await client.post(
                    f"/api/orders/{order.id}/status",
                    headers={"Authorization": f"Bearer {token_for(rider)}"},
                    json={"status": status},
                )
                assert changed.status_code == 200
            assert (await next_sse_event(lines))["data"]["status"] == "PICKED_UP"
            assert (await next_sse_event(lines))["data"]["status"] == "DELIVERED"
            assert (await next_sse_event(lines))["event"] == "end"


async def test_sse_heartbeat_and_disconnect_cleanup(
    client, db_session, tcp_server, monkeypatch
):
    order, customer, _, _, _ = await make_tracking_order(db_session)
    settings = get_settings()
    monkeypatch.setattr(settings, "TRACK_HEARTBEAT_SECONDS", 1)
    topic = order_topic(str(order.id))
    async with httpx.AsyncClient(timeout=httpx.Timeout(20, connect=2)) as stream_client:
        async with stream_client.stream(
            "GET",
            f"{tcp_server}/api/orders/{order.id}/track",
            headers={"Authorization": f"Bearer {token_for(customer)}"},
        ) as response:
            lines = response.aiter_lines()
            await next_sse_event(lines)
            assert broker.subscriber_count(topic) == 1
            heartbeat = await next_sse_event(lines, timeout=2)
            assert heartbeat == {"event": "comment", "data": "keepalive"}
        async with asyncio.timeout(1):
            while broker.subscriber_count(topic):
                await asyncio.sleep(0.01)
    assert broker.subscriber_count(topic) == 0


async def test_two_hundred_rider_subscribers_receive_ping_without_db_queries(
    client,
):
    rider_id = str(uuid4())
    topic = rider_topic(rider_id)
    subscriptions = [broker.subscribe(topic) for _ in range(200)]
    statements: list[str] = []

    def count_query(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count_query)
    started = time.perf_counter()
    try:
        response = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {create_access_token(rider_id, 'rider')}"},
            json={"lat": 28.6139, "lng": 77.209},
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count_query)
    elapsed = time.perf_counter() - started
    try:
        assert response.status_code == 200
        assert elapsed < 1
        assert statements == []
        assert [subscription.get_nowait().event for subscription in subscriptions] == [
            "location"
        ] * 200
    finally:
        for subscription in subscriptions:
            broker.unsubscribe(topic, subscription)


async def test_ping_without_subscribers_does_not_query_postgres(client):
    rider_id = str(uuid4())
    assert broker.subscriber_count(rider_topic(rider_id)) == 0
    statements: list[str] = []

    def count_query(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", count_query)
    try:
        response = await client.post(
            f"/api/riders/{rider_id}/location",
            headers={"Authorization": f"Bearer {create_access_token(rider_id, 'rider')}"},
            json={"lat": 28.6139, "lng": 77.209},
        )
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", count_query)
    assert response.status_code == 200
    assert statements == []


async def test_get_order_adds_tracking_fields(client, db_session):
    order, customer, _, _, _ = await make_tracking_order(db_session)
    response = await client.get(
        f"/api/orders/{order.id}",
        headers={"Authorization": f"Bearer {token_for(customer)}"},
    )
    assert response.status_code == 200
    assert response.json()["eta_seconds"] is None
    assert response.json()["rider_location"] is None
