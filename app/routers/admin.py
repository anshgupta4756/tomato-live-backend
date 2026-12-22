from collections import Counter

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import require_roles
from app.db.session import get_db
from app.models.order import Order
from app.models.user import User
from app.services.support import classify_order_delay, load_order_delay_context

router = APIRouter(prefix="/api/admin", tags=["admin"])


@router.get("/delays")
async def list_order_delays(
    admin: User = Depends(require_roles("admin")),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    del admin
    result = await db.execute(select(Order).order_by(Order.created_at.desc()))
    orders = result.scalars().all()

    counts: Counter[str] = Counter()
    classified_orders: list[dict] = []
    for order in orders:
        expired_count, accepted_offer_at = await load_order_delay_context(db, order.id)
        classification = classify_order_delay(
            order,
            expired_offers_count=expired_count,
            accepted_offer_at=accepted_offer_at,
        )
        reason = classification["reason"]
        counts[reason] += 1
        classified_orders.append(
            {
                "order_id": str(order.id),
                "reason": reason,
                "evidence": classification["evidence"],
            }
        )

    return {
        "counts": dict(counts),
        "orders": classified_orders,
    }
