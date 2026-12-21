import hashlib
import json
from decimal import Decimal, InvalidOperation
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Response
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user
from app.core.errors import AppError
from app.db.session import get_db
from app.models.order import Order, OrderEvent
from app.models.user import User
from app.services.order_serializer import serialize_order

router = APIRouter(prefix="/api/orders", tags=["orders"])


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
            raise AppError(422, "VALIDATION_ERROR", "Request validation failed", [
                {"field": "items", "message": "Each item must be an object"}
            ])
        name = item.get("name")
        price = item.get("price", item.get("unit_price"))
        quantity = item.get("quantity", item.get("qty"))
        if not isinstance(name, str) or not name.strip():
            raise AppError(422, "VALIDATION_ERROR", "Request validation failed", [
                {"field": "items.name", "message": "Name must be non-empty"}
            ])
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise AppError(422, "VALIDATION_ERROR", "Request validation failed", [
                {"field": "items.quantity", "message": "Quantity must be an integer >= 1"}
            ])
        try:
            price_value = Decimal(str(price))
        except (InvalidOperation, TypeError):
            raise AppError(422, "VALIDATION_ERROR", "Request validation failed", [
                {"field": "items.price", "message": "Price must be >= 0"}
            ]) from None
        if price_value < 0:
            raise AppError(422, "VALIDATION_ERROR", "Request validation failed", [
                {"field": "items.price", "message": "Price must be >= 0"}
            ])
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

    restaurant_id_text = body.get("restaurant_id")
    try:
        restaurant_id = UUID(str(restaurant_id_text))
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found") from None
    restaurant = await db.scalar(select(User).where(User.id == restaurant_id))
    if restaurant is None or restaurant.role != "restaurant":
        raise AppError(404, "RESTAURANT_NOT_FOUND", "Restaurant not found")

    items = normalize_items(body)
    if not items and body.get("total") is None:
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

    if body.get("total") is not None:
        try:
            total = Decimal(str(body["total"]))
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
        statement = insert(Order).values(values).on_conflict_do_nothing(
            constraint="uq_orders_customer_idempotency"
        ).returning(Order.id)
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
        return serialize_order(order)
    if user.role == "customer" and order.customer_id == user.id:
        return serialize_order(order)
    if user.role == "restaurant" and order.restaurant_id == user.id:
        return serialize_order(order)
    if user.role == "rider" and order.rider_id == user.id:
        return serialize_order(order)
    raise AppError(403, "FORBIDDEN", "Forbidden")
