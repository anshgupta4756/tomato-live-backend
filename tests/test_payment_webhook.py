import asyncio
import hashlib
import hmac
import json
import time
from uuid import uuid4

from sqlalchemy import func, select

from app.core.config import get_settings
from app.models.order import Order, WebhookEvent

SECRET = "test-webhook-secret"


async def create_order(client, db_session, *, status="PLACED"):
    customer = await client.post(
        "/api/auth/register",
        json={
            "email": f"{uuid4()}@customer.test",
            "password": "password123",
            "display_name": "Customer",
            "role": "customer",
        },
    )
    restaurant = await client.post(
        "/api/auth/register",
        json={
            "email": f"{uuid4()}@restaurant.test",
            "password": "password123",
            "display_name": "Restaurant",
            "role": "restaurant",
        },
    )
    assert customer.status_code == restaurant.status_code == 201
    restaurant_login = await client.post(
        "/api/auth/login",
        json={
            "email": restaurant.json()["email"],
            "password": "password123",
        },
    )
    customer_login = await client.post(
        "/api/auth/login",
        json={
            "email": customer.json()["email"],
            "password": "password123",
        },
    )
    order_response = await client.post(
        "/api/orders",
        headers={"Authorization": f"Bearer {customer_login.json()['access_token']}"},
        json={"restaurant_id": restaurant.json()["id"], "total": 17.25},
    )
    assert order_response.status_code == 201
    order = await db_session.get(Order, order_response.json()["id"])
    if status != "PLACED":
        order.status = status
        await db_session.commit()
    return order, restaurant_login.json()["access_token"]


def signed_headers(body: bytes, *, timestamp: int | None = None, secret: str = SECRET) -> dict:
    timestamp = int(time.time()) if timestamp is None else timestamp
    signature = hmac.new(
        secret.encode(),
        str(timestamp).encode() + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return {"X-Signature": f"t={timestamp},v1={signature}"}


def event_body(order_id, *, event_id=None, event_type="payment.succeeded", amount=17.25):
    payload = {
        "id": event_id or f"evt_{uuid4()}",
        "type": event_type,
        "data": {"order_id": str(order_id), "amount": amount},
    }
    return json.dumps(payload, separators=(",", ":")).encode()


async def send_event(client, body, headers=None):
    signature_headers = signed_headers(body) if headers is None else headers
    return await client.post(
        "/api/payments/webhook",
        content=body,
        headers={"Content-Type": "application/json", **signature_headers},
    )


async def test_payment_success_unlocks_acceptance(client, db_session):
    get_settings().PAYMENT_WEBHOOK_SECRET = SECRET
    order, restaurant_token = await create_order(client, db_session)
    blocked = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "ACCEPTED"},
    )
    assert blocked.status_code == 409
    assert blocked.json()["error"]["code"] == "PAYMENT_REQUIRED"

    body = event_body(order.id)
    response = await send_event(client, body)
    assert response.status_code == 200
    assert response.json() == {"status": "processed"}
    await db_session.refresh(order)
    assert order.payment_status == "PAID"
    assert order.paid_at is not None
    accepted = await client.post(
        f"/api/orders/{order.id}/status",
        headers={"Authorization": f"Bearer {restaurant_token}"},
        json={"status": "ACCEPTED"},
    )
    assert accepted.status_code == 200


async def test_invalid_signatures_and_stale_timestamps(client, db_session):
    get_settings().PAYMENT_WEBHOOK_SECRET = SECRET
    order, _ = await create_order(client, db_session)
    body = event_body(order.id)
    forged = await send_event(client, body, signed_headers(body, secret="wrong-secret"))
    assert forged.status_code == 401
    assert (await send_event(client, body[:-1] + b" ", signed_headers(body))).status_code == 401
    assert (await send_event(client, body, {})).status_code == 401
    assert (
        await send_event(client, body, {"X-Signature": "t=nope,v1=abcd"})
    ).status_code == 401
    for timestamp in (int(time.time()) - 600, int(time.time()) + 600):
        stale_headers = signed_headers(body, timestamp=timestamp)
        response = await send_event(client, body, stale_headers)
        assert response.status_code == 400
        assert response.json()["error"]["code"] == "STALE_WEBHOOK"


async def test_retries_and_concurrent_same_event_are_idempotent(client, db_session):
    get_settings().PAYMENT_WEBHOOK_SECRET = SECRET
    order, _ = await create_order(client, db_session)
    body = event_body(order.id, event_id="evt_repeat")
    assert (await send_event(client, body)).json() == {"status": "processed"}
    assert (await send_event(client, body)).json() == {"status": "duplicate"}
    count = await db_session.scalar(
        select(func.count(WebhookEvent.id)).where(WebhookEvent.id == "evt_repeat")
    )
    assert count == 1

    other_order, _ = await create_order(client, db_session)
    parallel_body = event_body(other_order.id, event_id="evt_parallel")
    responses = await asyncio.gather(*[send_event(client, parallel_body) for _ in range(20)])
    statuses = [response.json()["status"] for response in responses]
    assert statuses.count("processed") == 1
    assert statuses.count("duplicate") == 19
    parallel_count = await db_session.scalar(
        select(func.count(WebhookEvent.id)).where(WebhookEvent.id == "evt_parallel")
    )
    assert parallel_count == 1


async def test_different_events_racing_one_order(client, db_session):
    get_settings().PAYMENT_WEBHOOK_SECRET = SECRET
    order, _ = await create_order(client, db_session)
    bodies = [event_body(order.id) for _ in range(20)]
    responses = await asyncio.gather(*[send_event(client, body) for body in bodies])
    assert all(response.status_code == 200 for response in responses)
    assert [response.json()["status"] for response in responses].count("processed") == 1
    await db_session.refresh(order)
    assert order.payment_status == "PAID"


async def test_amount_unknown_order_ignored_and_raw_body(client, db_session):
    get_settings().PAYMENT_WEBHOOK_SECRET = SECRET
    order, _ = await create_order(client, db_session)
    event_id = f"evt_{uuid4()}"
    body = (
        f'{{ "data":{{"amount":17.25,"order_id":"{order.id}"}},'
        f'"type":"payment.succeeded","id":"{event_id}" }}'
    ).encode()
    assert (await send_event(client, body)).json() == {"status": "processed"}

    pending_order, _ = await create_order(client, db_session)
    mismatch_id = f"evt_{uuid4()}"
    mismatch = event_body(pending_order.id, event_id=mismatch_id, amount=99)
    response = await send_event(client, mismatch)
    assert response.status_code == 422
    await db_session.refresh(pending_order)
    assert pending_order.payment_status == "PENDING"
    assert await db_session.get(WebhookEvent, mismatch_id) is None

    unknown_id = f"evt_{uuid4()}"
    unknown = event_body(uuid4(), event_id=unknown_id)
    response = await send_event(client, unknown)
    assert response.status_code == 404
    assert await db_session.get(WebhookEvent, unknown_id) is None

    ignored = event_body(order.id, event_type="payment.failed")
    assert (await send_event(client, ignored)).json() == {"status": "ignored"}


async def test_cancelled_order_ignored_and_bad_payload(client, db_session):
    get_settings().PAYMENT_WEBHOOK_SECRET = SECRET
    order, _ = await create_order(client, db_session, status="CANCELLED")
    body = event_body(order.id)
    assert (await send_event(client, body)).json() == {"status": "ignored"}
    await db_session.refresh(order)
    assert order.payment_status == "PENDING"

    bad_body = b'{"id":"evt_bad","type":"payment.succeeded"}'
    response = await send_event(client, bad_body)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_PAYLOAD"
