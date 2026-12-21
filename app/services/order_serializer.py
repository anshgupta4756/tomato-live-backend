from decimal import Decimal

from app.models.order import Order


def serialize_order(order: Order) -> dict:
    total = order.total
    if isinstance(total, Decimal):
        total_value = float(total)
    else:
        total_value = float(total)
    return {
        "id": str(order.id),
        "status": order.status,
        "total": total_value,
        "payment_status": order.payment_status,
        "customer_id": str(order.customer_id),
        "restaurant_id": str(order.restaurant_id),
        "rider_id": str(order.rider_id) if order.rider_id else None,
        "items": order.items,
        "delivery": (
            {"lat": order.delivery_lat, "lng": order.delivery_lng}
            if order.delivery_lat is not None and order.delivery_lng is not None
            else None
        ),
        "created_at": order.created_at.isoformat(),
        "updated_at": order.updated_at.isoformat(),
    }
