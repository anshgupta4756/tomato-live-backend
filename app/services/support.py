from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.order import Order
from app.services.locations import get_location


async def get_order_status_tool(db: AsyncSession, order_id: UUID) -> Order | None:
    return await db.get(Order, order_id)


async def get_rider_location_tool(rider_id: str) -> dict[str, float | str] | None:
    return await get_location(rider_id)
