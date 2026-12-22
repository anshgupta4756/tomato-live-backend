from uuid import UUID

import jwt
from asyncpg.exceptions import DeadlockDetectedError, SerializationError
from fastapi import APIRouter, Depends, Header
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_current_user
from app.core.errors import AppError
from app.core.security import decode_access_token
from app.db.session import AsyncSessionLocal, get_db
from app.models.dispatch import DispatchJob, Offer
from app.models.order import Order
from app.models.user import RiderProfile, User
from app.services.broker import broker, order_topic
from app.services.order_serializer import serialize_order

router = APIRouter(prefix="/api/riders", tags=["riders"])


def parse_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "OFFER_NOT_FOUND", "Offer not found") from None


@router.get("/{rider_id}/offers")
async def get_offers(
    rider_id: str,
    authorization: str | None = Header(default=None, alias="Authorization"),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required")
    try:
        claims = decode_access_token(authorization[7:].strip())
        actor_id = UUID(claims["sub"])
    except (jwt.PyJWTError, KeyError, TypeError, ValueError):
        raise AppError(401, "UNAUTHENTICATED", "Authentication required") from None
    try:
        parsed_rider = UUID(rider_id)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "RIDER_NOT_FOUND", "Rider not found") from None
    # The signed claims authorize this high-frequency read without a redundant user lookup.
    if claims.get("role") != "admin" and (
        claims.get("role") != "rider" or actor_id != parsed_rider
    ):
        raise AppError(403, "FORBIDDEN", "Forbidden")

    rows = (
        await db.execute(
            select(Offer.id, Offer.order_id, Offer.expires_at, Order.restaurant_id)
            .join(Order, Order.id == Offer.order_id)
            .where(
                Offer.rider_id == parsed_rider,
                Offer.status == "PENDING",
                Offer.expires_at > func.now(),
                Order.status == "READY",
                Order.rider_id.is_(None),
            )
            .order_by(Offer.created_at)
        )
    ).all()
    return {
        "offers": [
            {
                "offer_id": str(offer_id),
                "order_id": str(order_id),
                "expires_at": expires_at.isoformat(),
                "restaurant_id": str(restaurant_id),
            }
            for offer_id, order_id, expires_at, restaurant_id in rows
        ]
    }


async def replay_payload(db: AsyncSession, offer: Offer) -> dict:
    order = await db.get(Order, offer.order_id)
    if order is None:
        raise AppError(404, "OFFER_NOT_FOUND", "Offer not found")
    return {
        "offer_id": str(offer.id),
        "order_id": str(order.id),
        "status": "ACCEPTED",
        "order": serialize_order(order),
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(
    rider_id: str,
    offer_id: str,
    user: User = Depends(get_current_user),  # noqa: B008
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    try:
        parsed_rider = UUID(rider_id)
        parsed_offer = UUID(offer_id)
    except (TypeError, ValueError, AttributeError):
        raise AppError(404, "OFFER_NOT_FOUND", "Offer not found") from None
    if user.role != "admin" and (user.role != "rider" or user.id != parsed_rider):
        raise AppError(403, "FORBIDDEN", "Forbidden")

    for attempt in range(3):
        try:
            claimed = (
                await db.execute(
                    # Lock the offer first to preserve offers -> orders -> profiles order.
                    update(Offer)
                    .where(
                        Offer.id == parsed_offer,
                        Offer.rider_id == parsed_rider,
                        Offer.status == "PENDING",
                        Offer.expires_at > func.now(),
                    )
                    .values(status="ACCEPTED", responded_at=func.now())
                    .returning(Offer.order_id)
                )
            ).scalar_one_or_none()
            if claimed is None:
                offer = await db.get(Offer, parsed_offer)
                if offer is None or offer.rider_id != parsed_rider:
                    await db.rollback()
                    raise AppError(404, "OFFER_NOT_FOUND", "Offer not found")
                if offer.status == "ACCEPTED":
                    if user.role == "admin" or offer.rider_id == user.id:
                        await db.refresh(offer)
                        await db.commit()
                        return await replay_payload(db, offer)
                await db.rollback()
                raise AppError(409, "OFFER_EXPIRED", "Offer expired")

            # This compare-and-set prevents separate offers from assigning the same order.
            order_result = await db.execute(
                update(Order)
                .where(
                    Order.id == claimed,
                    Order.rider_id.is_(None),
                    Order.status == "READY",
                )
                .values(rider_id=parsed_rider, updated_at=func.now())
                .returning(Order)
            )
            order = order_result.scalar_one_or_none()
            if order is None:
                await db.rollback()
                raise AppError(409, "ORDER_NOT_AVAILABLE", "Order is no longer available")

            # The conditional increment is the final guard against simultaneous capacity claims.
            capacity_result = await db.execute(
                update(RiderProfile)
                .where(
                    RiderProfile.user_id == parsed_rider,
                    RiderProfile.current_load < RiderProfile.capacity,
                )
                .values(current_load=RiderProfile.current_load + 1)
                .returning(RiderProfile.current_load)
            )
            if capacity_result.scalar_one_or_none() is None:
                await db.rollback()
                async with AsyncSessionLocal() as recovery:
                    await recovery.execute(
                        update(Offer)
                        .where(Offer.id == parsed_offer, Offer.status == "ACCEPTED")
                        .values(status="EXPIRED", responded_at=func.now())
                    )
                    # Move an existing deferred job forward after capacity prevented acceptance.
                    updated_job = await recovery.execute(
                        update(DispatchJob)
                        .where(
                            DispatchJob.order_id == claimed,
                            DispatchJob.status.in_(("QUEUED", "PROCESSING")),
                        )
                        .values(status="QUEUED", run_at=func.now(), locked_at=None)
                    )
                    if updated_job.rowcount == 0:
                        await recovery.execute(
                            insert(DispatchJob)
                            .values(order_id=claimed, status="QUEUED", run_at=func.now())
                            .on_conflict_do_nothing()
                        )
                    await recovery.commit()
                raise AppError(409, "RIDER_AT_CAPACITY", "Rider is at capacity")

            await db.commit()
            broker.publish(
                order_topic(str(order.id)),
                "assigned",
                {
                    "order_id": str(order.id),
                    "status": order.status,
                    "rider_id": str(parsed_rider),
                    "updated_at": order.updated_at.isoformat(),
                },
            )
            await db.refresh(order)
            return {
                "offer_id": str(parsed_offer),
                "order_id": str(claimed),
                "status": "ACCEPTED",
                "order": serialize_order(order),
            }
        except DBAPIError as exc:
            await db.rollback()
            orig = getattr(exc, "orig", None)
            if attempt < 2 and isinstance(orig, (DeadlockDetectedError, SerializationError)):
                continue
            raise
    raise AppError(500, "INTERNAL_ERROR", "Internal server error")
