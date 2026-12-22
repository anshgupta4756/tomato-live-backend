import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask

from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import decode_access_token
from app.db.session import get_db
from app.models.order import Order
from app.models.user import User
from app.services.broker import (
    BrokerEvent,
    SubscriberQueue,
    broker,
    order_topic,
    rider_topic,
)
from app.services.eta import compute_eta
from app.services.locations import get_location

router = APIRouter(prefix="/api/orders", tags=["orders"])
TERMINAL_STATUSES = {"DELIVERED", "CANCELLED"}


def _sse(event: str, data: dict[str, object]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _position(location: dict[str, float | str] | None) -> tuple[float, float] | None:
    if location is None:
        return None
    return float(location["lat"]), float(location["lng"])


def _is_newer(timestamp: str | None, previous: str | None) -> bool:
    if timestamp is None:
        return True
    if previous is None:
        return True
    return datetime.fromisoformat(timestamp) > datetime.fromisoformat(previous)


async def _wait_for_events(
    order_subscription: SubscriberQueue,
    rider_subscription: SubscriberQueue | None,
    timeout: float,
) -> list[tuple[str, BrokerEvent]]:
    tasks: dict[asyncio.Task[BrokerEvent], str] = {
        asyncio.create_task(order_subscription.get()): "order"
    }
    if rider_subscription is not None:
        tasks[asyncio.create_task(rider_subscription.get())] = "rider"
    try:
        done, pending = await asyncio.wait(
            tasks,
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            return []
        return [(tasks[task], task.result()) for task in done]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


@router.get("/{order_id}/track")
async def track_order(
    order_id: str,
    request: Request,
    token: str | None = Query(default=None),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> StreamingResponse:
    authorization = request.headers.get("Authorization")
    if authorization is not None:
        if not authorization.startswith("Bearer "):
            raise AppError(401, "UNAUTHENTICATED", "Authentication required")
        access_token = authorization[7:].strip()
    else:
        access_token = token
    if not access_token:
        raise AppError(401, "UNAUTHENTICATED", "Authentication required")
    try:
        claims = decode_access_token(access_token)
        actor_id = UUID(claims["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required") from None

    # Role claims alone must not grant tracking access without a matching database actor.
    actor = await db.get(User, actor_id)
    if actor is None:
        raise AppError(401, "UNAUTHENTICATED", "Authentication required")
    try:
        parsed_order_id = UUID(order_id)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found") from None

    topic = order_topic(str(parsed_order_id))
    order_subscription = broker.subscribe(topic)
    subscriptions: list[tuple[str, SubscriberQueue]] = [(topic, order_subscription)]
    keep_subscription = False
    try:
        order = await db.get(Order, parsed_order_id)
        if order is None:
            raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
        allowed = actor.role == "admin" or (
            actor.role == "customer" and actor.id == order.customer_id
        ) or (actor.role == "restaurant" and actor.id == order.restaurant_id) or (
            actor.role == "rider" and actor.id == order.rider_id
        )
        if not allowed:
            raise AppError(403, "FORBIDDEN", "Forbidden")
        restaurant = await db.get(User, order.restaurant_id)
        restaurant_pos = (
            (restaurant.lat, restaurant.lng)
            if restaurant is not None and restaurant.lat is not None and restaurant.lng is not None
            else None
        )
        delivery_pos = (
            (order.delivery_lat, order.delivery_lng)
            if order.delivery_lat is not None and order.delivery_lng is not None
            else None
        )
        order_state = {
            "order_id": str(order.id),
            "status": order.status,
            "rider_id": str(order.rider_id) if order.rider_id is not None else None,
            "updated_at": order.updated_at.isoformat(),
        }
        await db.close()
        keep_subscription = True
    finally:
        if not keep_subscription:
            broker.unsubscribe(topic, order_subscription)

    async def stream() -> AsyncIterator[str]:
        rider_id = order_state["rider_id"]
        rider_subscription: SubscriberQueue | None = None
        last_state_updated_at = order_state["updated_at"]
        last_location_updated_at: str | None = None

        def cleanup() -> None:
            for subscription_topic, subscription in subscriptions:
                broker.unsubscribe(subscription_topic, subscription)
            subscriptions.clear()

        try:
            if rider_id is not None:
                current_rider_topic = rider_topic(rider_id)
                rider_subscription = broker.subscribe(current_rider_topic)
                subscriptions.append((current_rider_topic, rider_subscription))
            rider_location = await get_location(rider_id) if rider_id is not None else None
            last_location_updated_at = (
                str(rider_location["updated_at"]) if rider_location is not None else None
            )
            eta = compute_eta(
                order_state["status"],
                _position(rider_location),
                restaurant_pos,
                delivery_pos,
                get_settings().AVG_SPEED_KMPH,
            )["eta_seconds"]
            yield _sse(
                "snapshot",
                {
                    "order_id": order_state["order_id"],
                    "status": order_state["status"],
                    "rider_id": rider_id,
                    "rider_location": rider_location,
                    "eta_seconds": eta,
                },
            )
            if order_state["status"] in TERMINAL_STATUSES:
                yield _sse("status", order_state)
                yield _sse("end", {"order_id": order_state["order_id"]})
                return

            heartbeat_seconds = get_settings().TRACK_HEARTBEAT_SECONDS
            while True:
                messages = await _wait_for_events(
                    order_subscription,
                    rider_subscription,
                    heartbeat_seconds,
                )
                if not messages:
                    yield ": keepalive\n\n"
                    continue
                for source, message in messages:
                    if source == "order" and message.event in {"status", "assigned"}:
                        timestamp = message.data.get("updated_at")
                        if not _is_newer(timestamp, last_state_updated_at):
                            continue
                        if isinstance(timestamp, str):
                            last_state_updated_at = timestamp
                        if message.event == "assigned":
                            new_rider_id = message.data.get("rider_id")
                            if not isinstance(new_rider_id, str):
                                continue
                            if rider_subscription is not None:
                                broker.unsubscribe(
                                    rider_topic(str(rider_id)),
                                    rider_subscription,
                                )
                            rider_id = new_rider_id
                            current_rider_topic = rider_topic(rider_id)
                            rider_subscription = broker.subscribe(current_rider_topic)
                            subscriptions.append((current_rider_topic, rider_subscription))
                            yield _sse("assigned", message.data)
                            rider_location = await get_location(rider_id)
                            if rider_location is not None:
                                last_location_updated_at = str(rider_location["updated_at"])
                                yield _location_event(
                                    order_state,
                                    rider_id,
                                    rider_location,
                                    restaurant_pos,
                                    delivery_pos,
                                )
                            continue

                        order_state.update(message.data)
                        yield _sse("status", message.data)
                        if message.data.get("status") in TERMINAL_STATUSES:
                            yield _sse("end", {"order_id": order_state["order_id"]})
                            return
                    elif (
                        source == "rider"
                        and message.event == "location"
                        and rider_id is not None
                        and message.data.get("rider_id") == rider_id
                    ):
                        updated_at = message.data.get("updated_at")
                        if not _is_newer(updated_at, last_location_updated_at):
                            continue
                        if isinstance(updated_at, str):
                            last_location_updated_at = updated_at
                        yield _location_event(
                            order_state,
                            rider_id,
                            message.data,
                            restaurant_pos,
                            delivery_pos,
                        )
        finally:
            cleanup()

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
        background=BackgroundTask(
            lambda: broker.unsubscribe(topic, order_subscription)
        ),
    )


def _location_event(
    order_state: dict[str, str | None],
    rider_id: str,
    location: dict[str, float | str],
    restaurant_pos: tuple[float, float] | None,
    delivery_pos: tuple[float, float] | None,
) -> str:
    eta = compute_eta(
        str(order_state["status"]),
        _position(location),
        restaurant_pos,
        delivery_pos,
        get_settings().AVG_SPEED_KMPH,
    )
    return _sse(
        "location",
        {
            "order_id": order_state["order_id"],
            "rider_id": rider_id,
            "lat": location["lat"],
            "lng": location["lng"],
            "eta_seconds": eta["eta_seconds"],
            "distance_m": eta["distance_m"],
            "updated_at": location["updated_at"],
        },
    )
