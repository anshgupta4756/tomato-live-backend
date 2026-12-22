import logging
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
from app.services.llm import AnthropicLLMClient, LLMClient
from app.services.rate_limit import enforce_fixed_window_limit
from app.services.support import (
    OTHER_INTENT_REPLY,
    SYSTEM_PROMPT,
    TOOL_NAMES,
    build_tool_schemas,
    classify_order_delay,
    get_order_status_tool,
    get_rider_location_tool,
    is_grounded_answer,
    load_order_delay_context,
    make_tool_executor,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/support", tags=["support"])


def get_llm_client() -> LLMClient | None:
    settings = get_settings()
    if not settings.LLM_API_KEY:
        return None
    return AnthropicLLMClient(api_key=settings.LLM_API_KEY)


def _question_intent(question: str) -> str:
    normalized = question.casefold()
    if "classify" in normalized or "delay reason" in normalized:
        return "classify"
    if any(word in normalized for word in ("where", "location", "track", "status", "eta")):
        return "WHERE_IS_ORDER"
    if any(word in normalized for word in ("late", "delay", "why", "slow")):
        return "WHY_LATE"
    return "OTHER"


def _order_position(order: Order) -> tuple[float, float] | None:
    if order.delivery_lat is None or order.delivery_lng is None:
        return None
    return order.delivery_lat, order.delivery_lng


@router.post("/ask")
async def ask_support(
    body: dict,
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
    llm_client: LLMClient | None = Depends(get_llm_client),  # noqa: B008
) -> dict:
    settings = get_settings()
    await enforce_fixed_window_limit(
        "support", str(user.id), settings.SUPPORT_RATE_LIMIT_PER_MIN
    )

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

    if intent == "classify" and user.role != "admin":
        raise AppError(403, "FORBIDDEN", "Forbidden")

    order = await get_order_status_tool(db, order_id)
    # Return the same 404 for missing and non-owned orders so order existence is never leaked.
    allowed = order is not None and (
        user.role == "admin"
        or (user.role == "customer" and user.id == order.customer_id)
    )
    if not allowed or order is None:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if intent == "OTHER":
        return {
            "answer": OTHER_INTENT_REPLY,
            "order_id": str(order.id),
            "status": order.status,
            "rider_location": None,
            "eta_seconds": None,
            "tool_calls": [],
            "tools_used": [],
            "source": "fallback",
        }

    tool_calls: list[dict] = [
        {"name": TOOL_NAMES["get_order_status"], "arguments": {"order_id": str(order.id)}}
    ]
    tools_used: list[str] = [TOOL_NAMES["get_order_status"]]
    rider_location = None
    if order.rider_id is not None:
        rider_id = str(order.rider_id)
        rider_location = await get_rider_location_tool(rider_id)
        tool_calls.append(
            {"name": TOOL_NAMES["get_rider_location"], "arguments": {"rider_id": rider_id}}
        )
        tools_used.append(TOOL_NAMES["get_rider_location"])

    rider_position = (
        (float(rider_location["lat"]), float(rider_location["lng"]))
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
        settings.AVG_SPEED_KMPH,
    )["eta_seconds"]

    delay_classification = None
    if intent in {"WHY_LATE", "classify"}:
        expired_count, accepted_offer_at = await load_order_delay_context(db, order.id)
        delay_classification = classify_order_delay(
            order,
            expired_offers_count=expired_count,
            accepted_offer_at=accepted_offer_at,
            eta_seconds=eta_seconds,
            settings=settings,
        )
        tool_calls.append(
            {
                "name": TOOL_NAMES["classify_delay_reason"],
                "arguments": {"order_id": str(order.id), "status": order.status},
            }
        )
        tools_used.append(TOOL_NAMES["classify_delay_reason"])

    if intent == "WHERE_IS_ORDER":
        if order.rider_id is None:
            fallback_answer = (
                f"Your order status is {order.status}; a rider has not been assigned yet."
            )
        elif rider_location is None:
            fallback_answer = (
                f"Your order status is {order.status}; the rider's latest location "
                "is not available."
            )
        else:
            fallback_answer = (
                f"Your order status is {order.status}; the rider was last seen at "
                f"{rider_location['lat']}, {rider_location['lng']}."
            )
            if eta_seconds is not None:
                fallback_answer += f" The current ETA is about {eta_seconds} seconds."
    else:
        delay_label = (
            delay_classification["label"]
            if delay_classification is not None
            else "Insufficient data"
        )
        if delay_classification is not None and delay_classification["late"]:
            fallback_answer = (
                f"Your order status is {order.status}. It has exceeded the delivery SLA; "
                f"the classified reason is {delay_label.lower()}."
            )
        else:
            fallback_answer = (
                f"Your order status is {order.status}. The current stage points to "
                f"{delay_label.lower()}. The order is within the SLA window, "
                "so I can't confirm whether it is late."
            )

    answer = fallback_answer
    source = "fallback"
    if llm_client is not None:
        executor = make_tool_executor(db=db, order_id=order.id, caller=user)
        try:
            llm_result = await llm_client.run(
                SYSTEM_PROMPT,
                question,
                build_tool_schemas(),
                executor,
            )
            candidate_text = llm_result.get("text", "")
            if is_grounded_answer(candidate_text, order.status, eta_seconds):
                answer = candidate_text
                source = "llm"
                llm_tools = llm_result.get("tools_used") or []
                tools_used = list(dict.fromkeys(llm_tools))
                tool_calls = [{"name": name, "arguments": {}} for name in tools_used]
            else:
                logger.warning("LLM answer failed grounding guard for order %s", order.id)
        except Exception:
            logger.warning("LLM support call failed for order %s; using fallback", order.id)

    response = {
        "answer": answer,
        "order_id": str(order.id),
        "status": order.status,
        "rider_location": rider_location,
        "eta_seconds": eta_seconds,
        "tool_calls": tool_calls,
        "tools_used": tools_used,
        "source": source,
    }
    if delay_classification is not None:
        response["delay_classification"] = delay_classification
    return response
