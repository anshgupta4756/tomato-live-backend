
from fastapi import Depends

from app.core.config import get_settings
from app.core.deps import require_roles
from app.core.security import create_access_token
from app.main import app, seed_admin


@app.get("/test/admin-only", include_in_schema=False)
async def admin_only_route(
    user=Depends(require_roles("admin")),  # noqa: B008
):
    del user
    return {"ok": True}


async def register(client, role="customer", email="user@example.com"):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": email,
            "password": "password123",
            "display_name": "Test User",
            "role": role,
            "lat": 28.6139,
            "lng": 77.2090,
        },
    )
    return response


async def test_register_login_me(client):
    registered = await register(client)
    assert registered.status_code == 201
    assert "password_hash" not in registered.json()
    logged_in = await client.post(
        "/api/auth/login",
        json={"email": "user@example.com", "password": "password123"},
    )
    assert logged_in.status_code == 200
    body = logged_in.json()
    assert body["token_type"] == "bearer"
    me = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {body['access_token']}"},
    )
    assert me.status_code == 200
    assert me.json()["email"] == "user@example.com"


async def test_duplicate_email(client):
    assert (await register(client)).status_code == 201
    assert (await register(client)).status_code == 409
    assert (await register(client)).json()["error"]["code"] == "EMAIL_TAKEN"


async def test_short_password(client):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": "short@example.com",
            "password": "short",
            "display_name": "A",
            "role": "customer",
        },
    )
    assert response.status_code == 422


async def test_wrong_password(client):
    await register(client)
    response = await client.post(
        "/api/auth/login",
        json={"email": "user@example.com", "password": "wrongpassword"},
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "INVALID_CREDENTIALS"


async def test_expired_and_tampered_token(client):
    expired = create_access_token(
        "00000000-0000-0000-0000-000000000000",
        "customer",
        expires_minutes=-1,
    )
    response = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired}"})
    assert response.status_code == 401
    registered = await register(client)
    token = (
        await client.post(
            "/api/auth/login",
            json={"email": "user@example.com", "password": "password123"},
        )
    ).json()["access_token"]
    response = await client.get(
        "/api/auth/me",
        headers={"Authorization": f"Bearer {token}tampered"},
    )
    assert response.status_code == 401
    assert registered.status_code == 201


async def test_role_guard(client):
    registered = await register(client)
    user_id = registered.json()["id"]
    token = create_access_token(user_id, "customer")
    response = await client.post(
        "/api/auth/register",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "email": "b@example.com",
            "password": "password123",
            "display_name": "B",
            "role": "admin",
        },
    )
    assert response.status_code == 422


async def test_admin_role_guard(client):
    registered = await register(client)
    token = create_access_token(registered.json()["id"], "customer")
    response = await client.get(
        "/test/admin-only",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "FORBIDDEN"


async def test_admin_seed_idempotent(client):
    settings = get_settings()
    settings.ADMIN_EMAIL = "seed-admin@example.com"
    settings.ADMIN_PASSWORD = "seed-password"
    await seed_admin()
    await seed_admin()
    login = await client.post(
        "/api/auth/login",
        json={"email": "seed-admin@example.com", "password": "seed-password"},
    )
    assert login.status_code == 200


async def test_eval_disabled(client):
    settings = get_settings()
    settings.ENABLE_EVAL_HOOKS = False
    response = await client.post(
        "/api/eval/actors",
        json={
            "riders": 1,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 28.6139, "lng": 77.209},
        },
    )
    assert response.status_code == 404


async def test_eval_enabled_shape_and_tokens(client):
    settings = get_settings()
    settings.ENABLE_EVAL_HOOKS = True
    response = await client.post(
        "/api/eval/actors",
        json={
            "riders": 3,
            "restaurants": 2,
            "customers": 4,
            "near": {"lat": 28.6139, "lng": 77.209},
            "rider_capacity": 5,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"riders", "restaurants", "customers"}
    assert len(body["riders"]) == 3
    assert len(body["restaurants"]) == 2
    assert len(body["customers"]) == 4
    assert all(actor["capacity"] == 5 for actor in body["riders"])
    for actor in body["riders"] + body["restaurants"] + body["customers"]:
        me = await client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {actor['token']}"},
        )
        assert me.status_code == 200


async def test_eval_twice_distinct(client):
    settings = get_settings()
    settings.ENABLE_EVAL_HOOKS = True
    payload = {"riders": 1, "restaurants": 1, "customers": 1, "near": {"lat": 0, "lng": 0}}
    first = await client.post("/api/eval/actors", json=payload)
    second = await client.post("/api/eval/actors", json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json()["riders"][0]["id"] != second.json()["riders"][0]["id"]
