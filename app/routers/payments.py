import hashlib
import hmac
import json
import time
from decimal import Decimal, InvalidOperation
from uuid import UUID

from fastapi import APIRouter, Header, Request
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.session import AsyncSessionLocal
from app.models.order import Order, WebhookEvent

router = APIRouter(prefix="/api/payments", tags=["payments"])


def parse_signature_header(value: str | None) -> tuple[int, list[str]] | None:
    if value is None:
        return None
    timestamp: int | None = None
    signatures: list[str] = []
    for component in value.split(","):
        key, separator, item = component.strip().partition("=")
        if not separator or not item:
            return None
        if key == "t":
            if timestamp is not None or not item.isdecimal():
                return None
            timestamp = int(item)
        elif key == "v1":
            if len(item) != 64 or any(char not in "0123456789abcdefABCDEF" for char in item):
                return None
            signatures.append(item)
        else:
            return None
    if timestamp is None or not signatures:
        return None
    return timestamp, signatures


def parse_payload(raw_body: bytes) -> tuple[str, str, UUID, Decimal] | None:
    try:
        payload = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    event_id = payload.get("id")
    event_type = payload.get("type")
    data = payload.get("data")
    if (
        not isinstance(event_id, str)
        or not event_id
        or not isinstance(event_type, str)
        or not isinstance(data, dict)
        or "order_id" not in data
        or "amount" not in data
    ):
        return None
    try:
        order_id = UUID(str(data["order_id"]))
        if isinstance(data["amount"], bool):
            return None
        amount = Decimal(str(data["amount"]))
    except (ValueError, TypeError, InvalidOperation):
        return None
    if not amount.is_finite():
        return None
    return event_id, event_type, order_id, amount


async def process_payment_event(
    db: AsyncSession,
    event_id: str,
    event_type: str,
    order_id: UUID,
    amount: Decimal,
) -> str:
    # The unique event insert and conditional payment update share one transaction,
    # so retries and concurrent deliveries cannot apply the same event twice.
    inserted_id = await db.scalar(
        insert(WebhookEvent)
        .values(id=event_id, type=event_type, order_id=order_id)
        .on_conflict_do_nothing(index_elements=[WebhookEvent.id])
        .returning(WebhookEvent.id)
    )
    if inserted_id is None:
        await db.rollback()
        return "duplicate"

    order = await db.scalar(select(Order).where(Order.id == order_id))
    if order is None:
        await db.rollback()
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    try:
        supplied_total = amount.quantize(Decimal("0.01"))
    except InvalidOperation:
        await db.rollback()
        raise AppError(
            422,
            "AMOUNT_MISMATCH",
            "Payment amount does not match the order total",
        ) from None
    if supplied_total != order.total.quantize(Decimal("0.01")):
        await db.rollback()
        raise AppError(422, "AMOUNT_MISMATCH", "Payment amount does not match the order total")

    updated_id = await db.scalar(
        update(Order)
        .where(
            Order.id == order_id,
            Order.payment_status == "PENDING",
            Order.status == "PLACED",
        )
        .values(payment_status="PAID", paid_at=func.now(), updated_at=func.now())
        .returning(Order.id)
    )
    await db.commit()
    return "processed" if updated_id is not None else "ignored"


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
) -> dict[str, str]:
    raw_body = await request.body()
    parsed_signature = parse_signature_header(x_signature)
    secret = get_settings().PAYMENT_WEBHOOK_SECRET
    if parsed_signature is None or not secret:
        raise AppError(401, "INVALID_SIGNATURE", "Invalid webhook signature")
    timestamp, signatures = parsed_signature
    # The provider signs these exact bytes; parsing first could hide payload tampering.
    signed_content = str(timestamp).encode("ascii") + b"." + raw_body
    expected = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, candidate.lower()) for candidate in signatures):
        raise AppError(401, "INVALID_SIGNATURE", "Invalid webhook signature")
    # Timestamp tolerance limits replay of a previously captured valid request.
    if abs(int(time.time()) - timestamp) > get_settings().WEBHOOK_TOLERANCE_SECONDS:
        raise AppError(400, "STALE_WEBHOOK", "Webhook timestamp is outside the allowed tolerance")

    payload = parse_payload(raw_body)
    if payload is None:
        raise AppError(400, "INVALID_PAYLOAD", "Invalid webhook payload")
    event_id, event_type, order_id, amount = payload
    if event_type != "payment.succeeded":
        return {"status": "ignored"}
    async with AsyncSessionLocal() as db:
        return {
            "status": await process_payment_event(db, event_id, event_type, order_id, amount)
        }
