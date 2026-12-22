from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order
from app.services.locations import get_location


async def get_order_status_tool(db: AsyncSession, order_id: UUID) -> Order | None:
    return await db.get(Order, order_id)


async def get_rider_location_tool(rider_id: str) -> dict[str, float | str] | None:
    return await get_location(rider_id)


def classify_delay_reason_tool(
    order_status: str,
    rider_assigned: bool,
    rider_location: dict[str, float | str] | None,
) -> dict[str, object]:
    if order_status == "DELIVERED":
        reason_code = "completed"
        label = "Order completed"
        evidence = ["order.status=DELIVERED"]
    elif order_status == "CANCELLED":
        reason_code = "cancelled"
        label = "Order cancelled"
        evidence = ["order.status=CANCELLED"]
    elif order_status in {"PLACED", "ACCEPTED"}:
        reason_code = "restaurant_preparation"
        label = "Restaurant preparation"
        rider_state = "assigned" if rider_assigned else "null"
        evidence = [f"order.status={order_status}", f"order.rider_id is {rider_state}"]
    elif order_status == "READY" and not rider_assigned:
        reason_code = "awaiting_rider_assignment"
        label = "Awaiting rider assignment"
        evidence = ["order.status=READY", "order.rider_id is null"]
    elif rider_location is None:
        reason_code = "rider_location_unavailable"
        label = "Rider location unavailable"
        evidence = [f"order.status={order_status}", "no fresh rider location is available"]
    elif order_status == "READY":
        reason_code = "rider_to_restaurant"
        label = "Rider travelling to restaurant"
        evidence = ["order.status=READY", "fresh rider location is available"]
    elif order_status == "PICKED_UP":
        reason_code = "rider_to_customer"
        label = "Rider travelling to customer"
        evidence = ["order.status=PICKED_UP", "fresh rider location is available"]
    else:
        reason_code = "insufficient_data"
        label = "Insufficient data"
        evidence = [f"order.status={order_status}"]
    return {
        "reason_code": reason_code,
        "label": label,
        "evidence": evidence,
        "late_confirmed": False,
    }
