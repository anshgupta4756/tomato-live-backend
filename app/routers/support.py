from uuid import UUID

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.deps import get_current_user
from app.core.errors import AppError
from app.db.session import get_db
from app.models.order import Order
from app.models.user import User
from app.services.eta import compute_eta
from app.services.support import (
    classify_delay_reason_tool,
    get_order_status_tool,
    get_rider_location_tool,
)

router = APIRouter(prefix="/api/support", tags=["support"])


def _question_intent(question: str) -> str:
    normalized = question.casefold()
    if "classify" in normalized or "delay reason" in normalized:
        return "classify"
    if "where" in normalized or "location" in normalized or "track" in normalized:
        return "where"
    if "late" in normalized or "delay" in normalized or "why" in normalized:
        return "late"
    raise AppError(
        422,
        "VALIDATION_ERROR",
        "Request validation failed",
        [{"field": "question", "message": "Ask where the order is or why it is late"}],
    )


def _order_position(order: Order) -> tuple[float, float] | None:
    if order.delivery_lat is None or order.delivery_lng is None:
        return None
    return order.delivery_lat, order.delivery_lng


@router.post("/ask")
async def ask_support(
    body: dict,
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    order_id_text = body.get("order_id")
    question = body.get("question", body.get("message"))
    if not isinstance(question, str) or not question.strip():
        raise AppError(
            422,
            "VALIDATION_ERROR",
            "Request validation failed",
            [{"field": "question", "message": "Question must be a non-empty string"}],
        )
    intent = (
        "classify"
        if body.get("intent") == "classify_delay"
        else _question_intent(question)
    )
    try:
        order_id = UUID(str(order_id_text))
    except (TypeError, ValueError, AttributeError):
        raise AppError(
            422,
            "VALIDATION_ERROR",
            "Request validation failed",
            [{"field": "order_id", "message": "Order id must be a UUID"}],
        ) from None

    order = await get_order_status_tool(db, order_id)
    if order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    if intent == "classify":
        allowed = user.role == "admin"
    else:
        allowed = user.role == "admin" or (
            user.role == "customer" and user.id == order.customer_id
        )
    if not allowed:
        raise AppError(403, "FORBIDDEN", "Forbidden")

    tool_calls = [{"name": "get_order_status", "arguments": {"order_id": str(order.id)}}]
    rider_location = None
    if order.rider_id is not None:
        rider_id = str(order.rider_id)
        rider_location = await get_rider_location_tool(rider_id)
        tool_calls.append(
            {"name": "get_rider_location", "arguments": {"rider_id": rider_id}}
        )
    rider_position = (
        (rider_location["lat"], rider_location["lng"])
        if rider_location is not None
        else None
    )
    restaurant = await db.get(User, order.restaurant_id)
    restaurant_position = (
        (restaurant.lat, restaurant.lng)
        if restaurant is not None and restaurant.lat is not None and restaurant.lng is not None
        else None
    )
    eta_seconds = compute_eta(
        order.status,
        rider_position,
        restaurant_position,
        _order_position(order),
        get_settings().AVG_SPEED_KMPH,
    )["eta_seconds"]
    delay_classification = None
    if intent in {"late", "classify"}:
        delay_classification = classify_delay_reason_tool(
            order.status,
            order.rider_id is not None,
            rider_location,
        )
        tool_calls.append(
            {
                "name": "classify_delay_reason",
                "arguments": {
                    "order_id": str(order.id),
                    "status": order.status,
                },
            }
        )

    if intent == "where":
        if order.rider_id is None:
            answer = f"Your order status is {order.status}; a rider has not been assigned yet."
        elif rider_location is None:
            answer = (
                f"Your order status is {order.status}; the rider's latest location "
                "is not available."
            )
        else:
            answer = (
                f"Your order status is {order.status}; the rider was last seen at "
                f"{rider_location['lat']}, {rider_location['lng']}."
            )
            if eta_seconds is not None:
                answer += f" The current ETA is about {eta_seconds} seconds."
    else:
        delay_label = (
            delay_classification["label"]
            if delay_classification is not None
            else "Insufficient data"
        )
        answer = (
            f"Your order status is {order.status}. The current stage points to "
            f"{delay_label.lower()} as a possible issue. The available data does not "
            "include a promised delivery time, so I can't confirm whether it is late."
        )

    response = {
        "answer": answer,
        "order_id": str(order.id),
        "status": order.status,
        "rider_location": rider_location,
        "eta_seconds": eta_seconds,
        "tool_calls": tool_calls,
    }
    if delay_classification is not None:
        response["delay_classification"] = delay_classification
    return response
