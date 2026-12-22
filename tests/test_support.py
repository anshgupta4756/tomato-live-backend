from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models.order import Order
from app.models.user import RiderProfile, User
from app.services.locations import record_ping


async def create_support_order(
    db: AsyncSession,
    *,
    status: str = "READY",
    assigned: bool = True,
) -> tuple[Order, User, User]:
    customer = User(role="customer", display_name="Support customer")
    other_customer = User(role="customer", display_name="Other customer")
    restaurant = User(role="restaurant", display_name="Support restaurant", lat=0, lng=0)
    rider = User(role="rider", display_name="Support rider", lat=0, lng=0)
    db.add_all([customer, other_customer, restaurant, rider])
    await db.flush()
    order = Order(
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        rider_id=rider.id if assigned else None,
        status=status,
        payment_status="PAID",
        items=[],
        total=Decimal("24.00"),
        delivery_lat=0,
        delivery_lng=0.01,
    )
    db.add(order)
    if assigned:
        db.add(RiderProfile(user_id=rider.id, capacity=2, current_load=1))
    await db.commit()
    await db.refresh(order)
    return order, customer, other_customer


def auth_headers(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {create_access_token(str(user.id), user.role)}"}


async def test_where_answer_uses_real_order_and_rider_tools(client, db_session):
    order, customer, _ = await create_support_order(db_session)
    await record_ping(str(order.rider_id), 0, 0.005)
    response = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": str(order.id), "question": "Where is my order?"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["order_id"] == str(order.id)
    assert body["status"] == "READY"
    assert body["rider_location"]["lng"] == pytest.approx(0.005, abs=1e-5)
    assert isinstance(body["eta_seconds"], int)
    assert "READY" in body["answer"]
    assert [tool["name"] for tool in body["tool_calls"]] == [
        "get_order_status",
        "get_rider_location",
    ]


async def test_late_answer_does_not_invent_deadline_or_delay(client, db_session):
    order, customer, _ = await create_support_order(
        db_session, status="ACCEPTED", assigned=False
    )
    response = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": str(order.id), "question": "Why is it late?"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ACCEPTED"
    assert body["rider_location"] is None
    assert body["eta_seconds"] is None
    assert "can't confirm whether it is late" in body["answer"]
    assert [tool["name"] for tool in body["tool_calls"]] == [
        "get_order_status",
        "classify_delay_reason",
    ]


async def test_support_unknown_malformed_and_forbidden_orders(client, db_session):
    order, customer, other_customer = await create_support_order(db_session)
    unknown = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": str(uuid4()), "question": "Where is my order?"},
    )
    malformed = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": "not-a-uuid", "question": "Where is my order?"},
    )
    forbidden = await client.post(
        "/api/support/ask",
        headers=auth_headers(other_customer),
        json={"order_id": str(order.id), "question": "Where is my order?"},
    )

    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "ORDER_NOT_FOUND"
    assert malformed.status_code == 422
    assert forbidden.status_code == 403


async def test_support_rejects_unrecognized_question(client, db_session):
    order, customer, _ = await create_support_order(db_session)
    response = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": str(order.id), "question": "Tell me a joke"},
    )
    assert response.status_code == 422
    assert response.json()["error"]["details"][0]["field"] == "question"


async def test_ops_classify_delay_uses_order_evidence_and_requires_admin(
    client, db_session
):
    order, customer, _ = await create_support_order(
        db_session, status="READY", assigned=False
    )
    admin = User(role="admin", display_name="Support admin")
    db_session.add(admin)
    await db_session.commit()

    classified = await client.post(
        "/api/support/ask",
        headers=auth_headers(admin),
        json={
            "order_id": str(order.id),
            "question": "Classify the delay reason for ops",
        },
    )
    denied = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={
            "order_id": str(order.id),
            "question": "Classify the delay reason for ops",
        },
    )

    assert classified.status_code == 200
    body = classified.json()
    assert body["delay_classification"] == {
        "reason_code": "awaiting_rider_assignment",
        "label": "Awaiting rider assignment",
        "evidence": ["order.status=READY", "order.rider_id is null"],
        "late_confirmed": False,
    }
    assert body["status"] == "READY"
    assert body["tool_calls"][-1]["name"] == "classify_delay_reason"
    assert denied.status_code == 403


async def test_delay_classifier_uses_fresh_location_state(client, db_session):
    order, customer, _ = await create_support_order(db_session, assigned=True)
    unavailable = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": str(order.id), "question": "Why is it late?"},
    )
    await record_ping(str(order.rider_id), 0, 0.005)
    available = await client.post(
        "/api/support/ask",
        headers=auth_headers(customer),
        json={"order_id": str(order.id), "question": "Why is it late?"},
    )

    assert unavailable.json()["delay_classification"]["reason_code"] == (
        "rider_location_unavailable"
    )
    assert available.json()["delay_classification"]["reason_code"] == "rider_to_restaurant"
    assert available.json()["delay_classification"]["late_confirmed"] is False
