import asyncio

from sqlalchemy import select

from app.core.config import get_settings
from app.main import seed_admin
from app.models.order import Order
from app.models.user import User


async def register(client, email, role):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "password123",
            "display_name": role.title(),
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
    return response.json()["access_token"]


async def test_create_computed_total(client):
    customer = await register(client, "customer@example.com", "customer")
    restaurant = await register(client, "restaurant@example.com", "restaurant")
    token = await login(client, "customer@example.com")
    response = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "restaurant_id": restaurant["id"],
            "items": [{"name": "Pizza", "unit_price": 12.5, "qty": 2}],
        },
    )
    assert response.status_code == 201
    assert response.json()["total"] == 25.0
    assert response.json()["customer_id"] == customer["id"]


async def test_create_only_total_and_bad_inputs(client):
    restaurant = await register(client, "restaurant2@example.com", "restaurant")
    customer = await register(client, "customer2@example.com", "customer")
    token = await login(client, "customer2@example.com")
    response = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}"},
        json={"restaurant_id": restaurant["id"], "total": 17.25, "items": []},
    )
    assert response.status_code == 201
    assert response.json()["total"] == 17.25

    for bad_quantity in (0, -1, True, 1.5):
        bad = await client.post(
            "/api/orders",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "restaurant_id": restaurant["id"],
                "items": [{"name": "X", "price": 10, "quantity": bad_quantity}],
            },
        )
        assert bad.status_code == 422

    no_total = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}"},
        json={"restaurant_id": restaurant["id"], "items": []},
    )
    assert no_total.status_code == 422
    assert customer["id"]


async def test_create_accepts_field_aliases_and_prefers_current_names(client):
    restaurant = await register(client, "alias-restaurant@example.com", "restaurant")
    await register(client, "alias-customer@example.com", "customer")
    token = await login(client, "alias-customer@example.com")
    headers = {"Authorization": f"Bearer {token}"}

    amount = await client.post(
        "/api/orders",
        headers=headers,
        json={"restaurantId": restaurant["id"], "amount": 11},
    )
    assert amount.status_code == 201
    assert amount.json()["total"] == 11

    order_total = await client.post(
        "/api/orders",
        headers=headers,
        json={"restaurantId": restaurant["id"], "order_total": 12},
    )
    assert order_total.status_code == 201
    assert order_total.json()["total"] == 12

    preferred = await client.post(
        "/api/orders",
        headers=headers,
        json={
            "restaurant_id": restaurant["id"],
            "restaurantId": "00000000-0000-0000-0000-000000000001",
            "total": 13,
            "amount": 99,
            "order_total": 98,
        },
    )
    assert preferred.status_code == 201
    assert preferred.json()["total"] == 13


async def test_unknown_restaurant_and_role(client):
    await register(client, "customer3@example.com", "customer")
    token = await login(client, "customer3@example.com")
    unknown = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}"},
        json={"restaurant_id": "00000000-0000-0000-0000-000000000001", "total": 10},
    )
    assert unknown.status_code == 404
    assert unknown.json()["error"]["code"] == "RESTAURANT_NOT_FOUND"

    restaurant = await register(client, "restaurant3@example.com", "restaurant")
    restaurant_token = await login(client, "restaurant3@example.com")
    forbidden = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"restaurant_id": restaurant["id"], "total": 10},
    )
    assert forbidden.status_code == 403


async def test_idempotency_replay_conflict_and_scoping(client):
    customer = await register(client, "customer4@example.com", "customer")
    customer2 = await register(client, "customer5@example.com", "customer")
    restaurant = await register(client, "restaurant4@example.com", "restaurant")
    token = await login(client, "customer4@example.com")
    token2 = await login(client, "customer5@example.com")
    payload = {
        "restaurant_id": restaurant["id"],
        "items": [{"name": "A", "price": 5, "quantity": 2}],
    }
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "same-key"}
    first = await client.post("/api/orders", headers=headers, json=payload)
    replay = await client.post("/api/orders", headers=headers, json=payload)
    assert first.status_code == replay.status_code == 201
    assert replay.headers["Idempotent-Replayed"] == "true"
    assert first.json()["id"] == replay.json()["id"]

    conflict = await client.post(
        "/api/orders",
        headers=headers,
        json={"restaurant_id": restaurant["id"], "total": 99},
    )
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"

    second_customer = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token2}", "Idempotency-Key": "same-key"},
        json=payload,
    )
    assert second_customer.status_code == 201
    assert second_customer.json()["customer_id"] == customer2["id"]

    no_key_one = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    no_key_two = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert no_key_one.status_code == no_key_two.status_code == 201
    assert no_key_one.json()["id"] != no_key_two.json()["id"]
    assert customer["id"]


async def test_25_concurrent_identical_requests(client):
    await register(client, "customer6@example.com", "customer")
    restaurant = await register(client, "restaurant5@example.com", "restaurant")
    token = await login(client, "customer6@example.com")
    payload = {"restaurant_id": restaurant["id"], "total": 20, "items": []}
    headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": "concurrent-key"}
    responses = await asyncio.gather(
        *[client.post("/api/orders", headers=headers, json=payload) for _ in range(25)]
    )
    ids = {response.json()["id"] for response in responses}
    assert len(ids) == 1
    assert all(response.status_code == 201 for response in responses)


async def test_get_permission_matrix(client, db_session):
    customer = await register(client, "owner@example.com", "customer")
    other_customer = await register(client, "other@example.com", "customer")
    restaurant = await register(client, "ownrest@example.com", "restaurant")
    other_restaurant = await register(client, "otherrest@example.com", "restaurant")
    await register(client, "rider@example.com", "rider")
    owner_token = await login(client, "owner@example.com")
    response = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {owner_token}"},
        json={"restaurant_id": restaurant["id"], "total": 12},
    )
    order_id = response.json()["id"]

    order = await db_session.get(Order, order_id)
    rider_id = await db_session.scalar(select(User.id).where(User.email == "rider@example.com"))
    order.rider_id = rider_id
    await db_session.commit()

    cases = [
        ("owner@example.com", 200),
        ("other@example.com", 403),
        ("ownrest@example.com", 200),
        ("otherrest@example.com", 403),
        ("rider@example.com", 200),
    ]
    for email, expected in cases:
        token = await login(client, email)
        result = await client.get(
            f"/api/orders/{order_id}",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert result.status_code == expected

    settings = get_settings()
    settings.ADMIN_EMAIL = "admin-c@example.com"
    settings.ADMIN_PASSWORD = "admin-password"
    await seed_admin()
    admin_login = await client.post(
        "/api/auth/login",
        json={"email": "admin-c@example.com", "password": "admin-password"},
    )
    admin_token = admin_login.json()["access_token"]
    admin_result = await client.get(
        f"/api/orders/{order_id}",
        headers={"Authorization": f"Bearer {admin_token}"},
    )
    assert admin_result.status_code == 200

    malformed = await client.get(
        "/api/orders/not-a-uuid",
        headers={"Authorization": f"Bearer {owner_token}"},
    )
    assert malformed.status_code == 404
    assert customer["id"] and other_customer["id"] and other_restaurant["id"]
