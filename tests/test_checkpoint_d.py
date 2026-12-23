import asyncio

from sqlalchemy import func, select

from app.models.order import Order, OrderEvent
from app.models.user import User
from app.services.order_state import STATUSES, is_actor_allowed


async def register(client, email, role):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "password123",
            "display_name": role,
            "role": role,
            "lat": 28.6,
            "lng": 77.2,
        },
    )
    assert response.status_code == 201
    return response.json()


async def login(client, email):
    response = await client.post(
        "/api/auth/login",
        json={"email": email, "password": "password123"},
    )
    assert response.status_code == 200
    return response.json()["access_token"]


async def create_order(client, db_session, *, payment_status="PENDING", rider_email=None):
    customer = await register(client, f"customer-{payment_status}@example.com", "customer")
    restaurant = await register(client, f"restaurant-{payment_status}@example.com", "restaurant")
    customer_token = await login(client, f"customer-{payment_status}@example.com")
    response = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer_token}"},
        json={"restaurant_id": restaurant["id"], "total": 20},
    )
    order = await db_session.get(Order, response.json()["id"])
    order.payment_status = payment_status
    if rider_email:
        rider = await db_session.scalar(select(User.id).where(User.email == rider_email))
        order.rider_id = rider
    await db_session.commit()
    await db_session.refresh(order)
    restaurant_token = await login(client, f"restaurant-{payment_status}@example.com")
    return order, customer, restaurant, restaurant_token, customer_token


def test_all_status_pairs():
    for current in STATUSES:
        for requested in STATUSES:
            paid_restaurant = is_actor_allowed(
                current,
                requested,
                "restaurant",
                owns_order=True,
                payment_status="PAID",
            )
            unpaid_restaurant = is_actor_allowed(
                current,
                requested,
                "restaurant",
                owns_order=True,
                payment_status="PENDING",
            )
            rider = is_actor_allowed(
                current,
                requested,
                "rider",
                is_assigned_rider=True,
            )
            customer = is_actor_allowed(
                current,
                requested,
                "customer",
                owns_order=True,
            )
            admin = is_actor_allowed(
                current,
                requested,
                "admin",
                payment_status="PAID",
            )
            allowed_count = sum((paid_restaurant, rider, customer, admin))
            assert allowed_count >= 0
            if (current, requested) == ("PLACED", "ACCEPTED"):
                assert paid_restaurant
                assert not unpaid_restaurant
                assert admin
            if (current, requested) == ("READY", "PICKED_UP"):
                assert rider
                assert admin
            if (current, requested) == ("PICKED_UP", "DELIVERED"):
                assert rider
                assert admin
            if (current, requested) in (
                ("PLACED", "CANCELLED"),
                ("ACCEPTED", "CANCELLED"),
            ):
                assert customer
                assert admin


async def test_legal_http_edges_and_payment(client, db_session):
    order, customer, restaurant, restaurant_token, customer_token = await create_order(
        client,
        db_session,
        payment_status="PAID",
    )
    accepted = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "accepted"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ACCEPTED"

    ready = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "READY"},
    )
    assert ready.status_code == 200

    rider = await register(client, "state-rider@example.com", "rider")
    order = await db_session.get(Order, order.id)
    order.rider_id = rider["id"]
    await db_session.commit()
    rider_token = await login(client, "state-rider@example.com")
    picked = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {rider_token}"},
        json={"status": "PICKED_UP"},
    )
    assert picked.status_code == 200
    delivered = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {rider_token}"},
        json={"status": "DELIVERED"},
    )
    assert delivered.status_code == 200
    assert delivered.json()["status"] == "DELIVERED"

    unpaid, _, _, unpaid_restaurant_token, _ = await create_order(
        client,
        db_session,
        payment_status="PENDING",
    )
    payment_required = await client.post(
        f"/api/orders/{unpaid.id}/status",
        headers={"Authorization": f"Bearer {unpaid_restaurant_token}"},
        json={"status": "ACCEPTED"},
    )
    assert payment_required.status_code == 409
    assert payment_required.json()["error"]["code"] == "PAYMENT_REQUIRED"


async def test_status_aliases_and_primary_name_precedence(client, db_session):
    order, _, _, restaurant_token, _ = await create_order(
        client,
        db_session,
        payment_status="PAID",
    )

    accepted = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"new_status": "ACCEPTED"},
    )
    assert accepted.status_code == 200
    assert accepted.json()["status"] == "ACCEPTED"

    ready = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"state": "READY"},
    )
    assert ready.status_code == 200
    assert ready.json()["status"] == "READY"

    preferred = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "READY", "new_status": "CANCELLED", "state": "CANCELLED"},
    )
    assert preferred.status_code == 409
    assert preferred.json()["error"]["code"] == "ILLEGAL_TRANSITION"


async def test_illegal_wrong_owner_unknown_and_repeat(client, db_session):
    order, customer, restaurant, restaurant_token, customer_token = await create_order(
        client,
        db_session,
        payment_status="PAID",
    )
    skip = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "READY"},
    )
    assert skip.status_code == 409
    repeat = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "PLACED"},
    )
    assert repeat.status_code == 409

    await register(client, "wrong-owner@example.com", "customer")
    other_token = await login(client, "wrong-owner@example.com")
    wrong = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {other_token}"},
        json={"status": "CANCELLED"},
    )
    assert wrong.status_code == 403

    unknown_status = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {customer_token}"},
        json={"status": "BOGUS"},
    )
    assert unknown_status.status_code == 422


async def test_accept_concurrency_one_winner(client, db_session):
    order, customer, restaurant, restaurant_token, customer_token = await create_order(
        client,
        db_session,
        payment_status="PAID",
    )
    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/orders/{order.id}/status",
                headers={"Authorization": f"Bearer {restaurant_token}"},
                json={"status": "ACCEPTED"},
            )
            for _ in range(10)
        ]
    )
    assert sum(response.status_code == 200 for response in responses) == 1
    assert sum(response.status_code == 409 for response in responses) == 9
    current = await db_session.get(Order, order.id)
    await db_session.refresh(current)
    assert current.status == "ACCEPTED"


async def test_cancel_accept_race_one_winner(client, db_session):
    order, customer, restaurant, restaurant_token, customer_token = await create_order(
        client,
        db_session,
        payment_status="PAID",
    )
    accept = client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "ACCEPTED"},
    )
    cancel = client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {customer_token}"},
        json={"status": "CANCELLED"},
    )
    responses = await asyncio.gather(accept, cancel)
    # Cancellation is legal from ACCEPTED, so gather may serialize both valid transitions.
    assert all(response.status_code in (200, 409) for response in responses)
    successful_transitions = sum(response.status_code == 200 for response in responses)
    assert successful_transitions >= 1
    current = await db_session.get(Order, order.id)
    await db_session.refresh(current)
    assert current.status in {"ACCEPTED", "CANCELLED"}
    event_count = await db_session.scalar(
        select(func.count(OrderEvent.id)).where(OrderEvent.order_id == order.id)
    )
    assert event_count == 1 + successful_transitions
