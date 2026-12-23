import hashlib
import json
from decimal import Decimal, InvalidOperation
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.db.session import get_db
from app.models.dispatch import DispatchJob
from app.models.order import Order, OrderEvent
from app.models.user import RiderProfile, User
from app.services.broker import broker, order_topic
from app.services.dispatch import dispatch_wake_event
from app.services.eta import compute_eta
from app.services.locations import get_location
from app.services.order_serializer import serialize_order
from app.services.order_state import is_actor_allowed

router = APIRouter(prefix="/api/orders", tags=["orders"])


def first_present(body: dict, field_names: tuple[str, ...]) -> object | None:
    for field_name in field_names:
        if field_name in body:
            return body[field_name]
    return None


def parse_location(body: dict) -> tuple[float | None, float | None]:
    location = body.get("delivery")
    if location is None:
        location = body.get("delivery_location")
    if location is None:
        location = body.get("location")
    if not isinstance(location, dict):
        return None, None
    lat = location.get("lat", location.get("latitude"))
    lng = location.get("lng", location.get("longitude"))
    if lat is None or lng is None:
        return None, None
    try:
        lat_value = float(lat)
        lng_value = float(lng)
    except (TypeError, ValueError):
        return None, None
    if not (-90 <= lat_value <= 90 and -180 <= lng_value <= 180):
        return None, None
    return lat_value, lng_value


def normalize_items(body: dict) -> list[dict]:
    raw_items = body.get("items")
    if not isinstance(raw_items, list):
        return []
    normalized: list[dict] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "Request validation failed",
                [{"field": "items", "message": "Each item must be an object"}],
            )
        name = item.get("name")
        price = item.get("price", item.get("unit_price"))
        quantity = item.get("quantity", item.get("qty"))
        if not isinstance(name, str) or not name.strip():
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "Request validation failed",
                [{"field": "items.name", "message": "Name must be non-empty"}],
            )
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "Request validation failed",
                [{"field": "items.quantity", "message": "Quantity must be an integer >= 1"}],
            )
        try:
            price_value = Decimal(str(price))
        except (InvalidOperation, TypeError):
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "Request validation failed",
                [{"field": "items.price", "message": "Price must be >= 0"}],
            ) from None
        if price_value < 0:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "Request validation failed",
                [{"field": "items.price", "message": "Price must be >= 0"}],
            )
        normalized.append(
            {
                "name": name.strip(),
                "price": float(price_value),
                "quantity": quantity,
            }
        )
    return normalized


@router.post("", status_code=201)
async def create_order(
    body: dict,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    if user.role != "customer":
        raise AppError(403, "FORBIDDEN", "Customer role required")
    if idempotency_key is not None and len(idempotency_key) > 255:
        raise AppError(422, "VALIDATION_ERROR", "Idempotency-Key exceeds 255 characters")

    restaurant_id_text = first_present(body, ("restaurant_id", "restaurantId"))
    try:
        restaurant_id = UUID(str(restaurant_id_text))
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found") from None
    restaurant = await db.scalar(select(User).where(User.id == restaurant_id))
    if restaurant is None or restaurant.role != "restaurant":
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found")

    items = normalize_items(body)
    total_value = first_present(body, ("total", "amount", "order_total"))
    if not items and total_value is None:
        raise AppError(422, "VALIDATION_ERROR", "Items or total must provide an order total")
    if items:
        if len(items) > 50:
            raise AppError(422, "VALIDATION_ERROR", "A maximum of 50 items is allowed")
        item_total = sum(
            (Decimal(str(item["price"])) * item["quantity"] for item in items),
            Decimal("0"),
        )
    else:
        item_total = None

    if total_value is not None:
        try:
            total = Decimal(str(total_value))
        except (InvalidOperation, TypeError):
            raise AppError(422, "VALIDATION_ERROR", "Total must be valid") from None
        if total < 0:
            raise AppError(422, "VALIDATION_ERROR", "Total must be >= 0")
    elif item_total is not None:
        total = item_total
    else:
        raise AppError(422, "VALIDATION_ERROR", "Items or total must provide an order total")

    lat, lng = parse_location(body)
    if lat is None or lng is None:
        lat = user.lat
        lng = user.lng

    normalized = {
        "restaurant_id": str(restaurant_id),
        "items": items,
        "total": str(total.quantize(Decimal("0.01"))),
        "delivery": {"lat": lat, "lng": lng},
    }
    request_hash = hashlib.sha256(
        json.dumps(normalized, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    values = {
        "customer_id": user.id,
        "restaurant_id": restaurant_id,
        "status": "PLACED",
        "payment_status": "PENDING",
        "items": items,
        "total": total.quantize(Decimal("0.01")),
        "delivery_lat": lat,
        "delivery_lng": lng,
        "idempotency_key": idempotency_key,
        "request_hash": request_hash,
    }
    if idempotency_key is not None:
        # This insert is the database arbiter for simultaneous identical requests.
        statement = (
            insert(Order)
            .values(values)
            .on_conflict_do_nothing(constraint="uq_orders_customer_idempotency")
            .returning(Order.id)
        )
        created_id = await db.scalar(statement)
    else:
        created_id = None

    if created_id is not None:
        order = await db.get(Order, created_id)
        db.add(OrderEvent(order_id=order.id, to_status="PLACED"))
        await db.commit()
        await db.refresh(order)
        return serialize_order(order)

    if idempotency_key is not None:
        existing = await db.scalar(
            select(Order).where(
                Order.customer_id == user.id,
                Order.idempotency_key == idempotency_key,
            )
        )
        if existing is not None:
            if existing.request_hash != request_hash:
                raise AppError(
                    409,
                    "IDEMPOTENCY_KEY_REUSED",
                    "Idempotency key reused with a different body",
                )
            response.headers["Idempotent-Replayed"] = "true"
            return serialize_order(existing)

    order = Order(**values)
    db.add(order)
    await db.flush()
    db.add(OrderEvent(order_id=order.id, to_status="PLACED"))
    await db.commit()
    await db.refresh(order)
    return serialize_order(order)


@router.post("/{order_id}/status")
async def change_order_status(
    order_id: str,
    body: dict,
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    try:
        parsed_id = UUID(order_id)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found") from None

    order = await db.get(Order, parsed_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    requested = first_present(body, ("status", "new_status", "state"))
    if not isinstance(requested, str) or requested.upper() not in (
        "PLACED",
        "ACCEPTED",
        "READY",
        "PICKED_UP",
        "DELIVERED",
        "CANCELLED",
    ):
        raise AppError(
            422,
            "VALIDATION_ERROR",
            "Request validation failed",
            [{"field": "status", "message": "Unknown order status"}],
        )
    requested = requested.upper()

    owns_order = (user.role == "restaurant" and order.restaurant_id == user.id) or (
        user.role == "customer" and order.customer_id == user.id
    )
    is_assigned_rider = (
        user.role == "rider" and order.rider_id is not None and order.rider_id == user.id
    )
    if user.role not in {"admin", "restaurant", "rider", "customer"}:
        raise AppError(403, "FORBIDDEN", "Forbidden")
    if user.role == "restaurant" and not owns_order:
        raise AppError(403, "FORBIDDEN", "Forbidden")
    if user.role == "customer" and not owns_order:
        raise AppError(403, "FORBIDDEN", "Forbidden")
    if user.role == "rider" and not is_assigned_rider:
        raise AppError(403, "FORBIDDEN", "Forbidden")

    if (
        order.status == "PLACED"
        and requested == "ACCEPTED"
        and order.payment_status != "PAID"
        and (user.role == "admin" or (user.role == "restaurant" and owns_order))
    ):
        raise AppError(409, "PAYMENT_REQUIRED", "Payment is required before acceptance")

    allowed = is_actor_allowed(
        order.status,
        requested,
        user.role,
        owns_order=owns_order,
        is_assigned_rider=is_assigned_rider,
        payment_status=order.payment_status,
    )
    if not allowed:
        raise AppError(
            409,
            "ILLEGAL_TRANSITION",
            f"Illegal transition from {order.status} to {requested}",
        )

    timestamp_column = {
        "ACCEPTED": "accepted_at",
        "READY": "ready_at",
        "PICKED_UP": "picked_up_at",
        "DELIVERED": "delivered_at",
        "CANCELLED": "cancelled_at",
    }.get(requested)
    values = {"status": requested, "updated_at": func.now()}
    if timestamp_column is not None:
        values[timestamp_column] = func.now()

    # The compare-and-set prevents simultaneous transitions from both succeeding.
    previous_status = order.status
    statement = (
        update(Order)
        .where(Order.id == parsed_id, Order.status == order.status)
        .values(**values)
        .returning(Order)
    )
    result = await db.execute(statement)
    updated = result.scalar_one_or_none()
    if updated is None:
        await db.rollback()
        current = await db.get(Order, parsed_id)
        if current is None:
            raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
        raise AppError(
            409,
            "ILLEGAL_TRANSITION",
            f"Illegal transition from {current.status} to {requested}",
        )

    await db.refresh(updated)
    db.add(
        OrderEvent(
            order_id=updated.id,
            from_status=previous_status,
            to_status=requested,
            actor_id=user.id,
            actor_role=user.role,
        )
    )
    if updated.status == "READY" and updated.rider_id is None:
        # Enqueue in the same transaction as READY so a worker can never lose the transition.
        await db.execute(
            insert(DispatchJob)
            .values(order_id=updated.id, status="QUEUED")
            .on_conflict_do_nothing()
        )
    if updated.status == "DELIVERED" or (
        updated.status == "CANCELLED" and updated.rider_id is not None
    ):
        rider_id = updated.rider_id
        if rider_id is not None:
            # Release capacity only after the order compare-and-set succeeds.
            await db.execute(
                update(RiderProfile)
                .where(RiderProfile.user_id == rider_id, RiderProfile.current_load > 0)
                .values(current_load=RiderProfile.current_load - 1)
            )
    await db.commit()
    broker.publish(
        order_topic(str(updated.id)),
        "status",
        {
            "order_id": str(updated.id),
            "status": updated.status,
            "rider_id": str(updated.rider_id) if updated.rider_id else None,
            "updated_at": updated.updated_at.isoformat(),
        },
    )
    await db.refresh(updated)
    if updated.status == "READY" and updated.rider_id is None:
        dispatch_wake_event.set()
    return serialize_order(updated)


async def tracking_fields(order: Order, db: AsyncSession) -> dict[str, object]:
    rider_location = (
        await get_location(str(order.rider_id)) if order.rider_id is not None else None
    )
    rider_pos = (
        (rider_location["lat"], rider_location["lng"])
        if rider_location is not None
        else None
    )
    restaurant_pos = None
    delivery_pos = None
    if order.rider_id is not None:
        restaurant = await db.get(User, order.restaurant_id)
        if restaurant is not None and restaurant.lat is not None and restaurant.lng is not None:
            restaurant_pos = (restaurant.lat, restaurant.lng)
        if order.delivery_lat is not None and order.delivery_lng is not None:
            delivery_pos = (order.delivery_lat, order.delivery_lng)
    eta = (
        compute_eta(
            order.status,
            rider_pos,
            restaurant_pos,
            delivery_pos,
            get_settings().AVG_SPEED_KMPH,
        )["eta_seconds"]
        if order.rider_id is not None
        else None
    )
    return {"eta_seconds": eta, "rider_location": rider_location}


@router.get("/{order_id}")
async def get_order(
    order_id: str,
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    try:
        parsed_id = UUID(order_id)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found") from None
    order = await db.get(Order, parsed_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    if user.role == "admin":
        response = serialize_order(order)
        response.update(await tracking_fields(order, db))
        return response
    if user.role == "customer" and order.customer_id == user.id:
        response = serialize_order(order)
        response.update(await tracking_fields(order, db))
        return response
    if user.role == "restaurant" and order.restaurant_id == user.id:
        response = serialize_order(order)
        response.update(await tracking_fields(order, db))
        return response
    if user.role == "rider" and order.rider_id == user.id:
        response = serialize_order(order)
        response.update(await tracking_fields(order, db))
        return response
    raise AppError(403, "FORBIDDEN", "Forbidden")
