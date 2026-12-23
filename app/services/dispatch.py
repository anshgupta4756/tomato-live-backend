import asyncio
import logging
import uuid
from datetime import datetime

from sqlalchemy import and_, exists, func, select, text, update
from sqlalchemy.dialects.postgresql import insert

from app.core.config import get_settings
from app.db.session import AsyncSessionLocal
from app.models.dispatch import DispatchJob, Offer
from app.models.order import Order
from app.models.user import RiderProfile, User
from app.services.locations import nearest_online_riders

logger = logging.getLogger(__name__)

dispatch_wake_event = asyncio.Event()


async def process_one_job(now_hint: datetime | None = None) -> bool:
    del now_hint
    settings = get_settings()
    async with AsyncSessionLocal() as db:
        claim = text(
            """
            UPDATE dispatch_jobs
            SET status='PROCESSING', locked_at=now(), attempts=attempts+1
            WHERE id=(
                SELECT id FROM dispatch_jobs
                WHERE (status='QUEUED' AND run_at<=now())
                   OR (status='PROCESSING' AND locked_at < now() - make_interval(secs => :timeout))
                ORDER BY run_at
                FOR UPDATE SKIP LOCKED
                LIMIT 1
            )
            RETURNING *
            """
        )
        # This SQL is the worker claim: only one worker can transition a job to PROCESSING.
        result = await db.execute(claim, {"timeout": settings.JOB_LOCK_TIMEOUT_SECONDS})
        job_row = result.mappings().first()
        if job_row is None:
            await db.rollback()
            return False

        job_id = job_row["id"]
        order_id = job_row["order_id"]
        attempts = job_row["attempts"]
        order_row = (
            await db.execute(
                select(Order, User.lat, User.lng)
                .join(User, User.id == Order.restaurant_id)
                .where(Order.id == order_id)
            )
        ).first()
        if order_row is None:
            await db.execute(
                update(DispatchJob)
                .where(DispatchJob.id == job_id)
                .values(status="DONE", locked_at=None)
            )
            await db.commit()
            return True
        order, restaurant_lat, restaurant_lng = order_row
        if order.status != "READY" or order.rider_id is not None:
            await db.execute(
                update(DispatchJob)
                .where(DispatchJob.id == job_id)
                .values(status="DONE", locked_at=None)
            )
            await db.commit()
            return True

        # Expire only this order's PENDING offers before deciding whether to resend.
        await db.execute(
            text(
                "UPDATE offers SET status='EXPIRED', responded_at=now() "
                "WHERE order_id=:order_id AND status='PENDING' AND expires_at <= now()"
            ),
            {"order_id": order_id},
        )
        # Return the DB connection before the Redis lookup; a slow Redis call
        # otherwise occupies a scarce PostgreSQL connection for every worker.
        await db.commit()
        origin_lat = restaurant_lat if restaurant_lat is not None else order.delivery_lat
        origin_lng = restaurant_lng if restaurant_lng is not None else order.delivery_lng
        if origin_lat is None or origin_lng is None:
            logger.warning("Dispatch exhausted: order %s has no dispatch origin", order_id)
            await db.execute(
                update(DispatchJob)
                .where(DispatchJob.id == job_id)
                .values(status="EXHAUSTED", locked_at=None)
            )
            await db.commit()
            return True

        candidates = await nearest_online_riders(
            float(origin_lat),
            float(origin_lng),
            settings.DISPATCH_RADIUS_M,
            400,
        )
        if not candidates:
            await reschedule_job(db, job_id, attempts, settings)
            return True

        candidate_ids = [uuid.UUID(rider_id) for rider_id, _ in candidates]
        offered = exists(
            select(Offer.id).where(
                Offer.order_id == order_id,
                Offer.rider_id == RiderProfile.user_id,
            )
        ).correlate(RiderProfile)
        rows = (
            await db.execute(
                select(
                    RiderProfile.user_id,
                    RiderProfile.capacity,
                    RiderProfile.current_load,
                    func.count(Offer.id)
                    .filter(and_(Offer.status == "PENDING", Offer.expires_at > func.now()))
                    .label("pending_offers"),
                )
                .outerjoin(
                    Offer,
                    and_(Offer.rider_id == RiderProfile.user_id),
                )
                .where(
                    RiderProfile.user_id.in_(candidate_ids),
                    ~offered,
                )
                .group_by(
                    RiderProfile.user_id,
                    RiderProfile.capacity,
                    RiderProfile.current_load,
                )
            )
        ).all()

        distance_by_rider = {uuid.UUID(rider_id): distance for rider_id, distance in candidates}
        eligible: list[tuple[float, uuid.UUID]] = []
        for rider_id, capacity, current_load, pending_count in rows:
            if current_load + pending_count < capacity:
                eligible.append((distance_by_rider[rider_id], rider_id))
        if not eligible:
            await reschedule_job(db, job_id, attempts, settings)
            return True

        # Vary exact-distance ties per order so one rider does not become a throughput bottleneck.
        eligible.sort(key=lambda item: (item[0], item[1].int ^ order_id.int))
        rider_id = eligible[0][1]
        statement = (
            insert(Offer)
            .values(
                order_id=order_id,
                rider_id=rider_id,
                status="PENDING",
                expires_at=func.now()
                + text(f"make_interval(secs => {settings.OFFER_TTL_SECONDS})"),
            )
            .on_conflict_do_nothing()
            .returning(Offer.id, Offer.expires_at)
        )
        inserted_offer = (await db.execute(statement)).first()
        if inserted_offer is None:
            pending_expiry = await db.scalar(
                select(Offer.expires_at).where(
                    Offer.order_id == order_id,
                    Offer.status == "PENDING",
                    Offer.expires_at > func.now(),
                )
            )
            # Unique constraints arbitrate concurrent offers; only a live offer needs a retry.
            job_values = {"status": "DONE", "locked_at": None}
            if pending_expiry is not None:
                job_values = {
                    "status": "QUEUED",
                    "run_at": pending_expiry,
                    "locked_at": None,
                }
            await db.execute(
                update(DispatchJob).where(DispatchJob.id == job_id).values(**job_values)
            )
            await db.commit()
            return True

        _, expires_at = inserted_offer
        await db.execute(
            update(DispatchJob)
            .where(DispatchJob.id == job_id)
            .values(status="QUEUED", run_at=expires_at, locked_at=None)
        )
        await db.commit()
        return True


async def reschedule_job(db, job_id, attempts, settings) -> None:
    if attempts > settings.DISPATCH_MAX_ATTEMPTS:
        await db.execute(
            update(DispatchJob)
            .where(DispatchJob.id == job_id)
            .values(status="EXHAUSTED", locked_at=None)
        )
    else:
        await db.execute(
            update(DispatchJob)
            .where(DispatchJob.id == job_id)
            .values(
                status="QUEUED",
                run_at=func.now()
                + text(f"make_interval(secs => {settings.DISPATCH_RETRY_SECONDS})"),
                locked_at=None,
            )
        )
    await db.commit()


async def assert_dispatch_invariants(db) -> None:
    pending = await db.execute(
        text(
            "SELECT order_id FROM offers "
            "WHERE status='PENDING' "
            "GROUP BY order_id HAVING count(*) > 1"
        )
    )
    if pending.first() is not None:
        raise RuntimeError("dispatch invariant violated: order has multiple pending offers")

    accepted = await db.execute(
        text(
            "SELECT order_id FROM offers "
            "WHERE status='ACCEPTED' "
            "GROUP BY order_id HAVING count(*) > 1"
        )
    )
    if accepted.first() is not None:
        raise RuntimeError("dispatch invariant violated: order has multiple accepted offers")

    missing_offer = await db.execute(
        text(
            "SELECT o.id FROM orders o "
            "WHERE o.rider_id IS NOT NULL "
            "AND (SELECT count(*) FROM offers f "
            "WHERE f.order_id=o.id AND f.status='ACCEPTED' AND f.rider_id=o.rider_id) != 1"
        )
    )
    if missing_offer.first() is not None:
        raise RuntimeError(
            "dispatch invariant violated: assigned order lacks exactly one accepted offer"
        )

    bad_load = await db.execute(
        text(
            "SELECT rp.user_id FROM rider_profiles rp "
            "WHERE rp.current_load != "
            "(SELECT count(*) FROM orders o "
            "WHERE o.rider_id=rp.user_id AND o.status IN ('READY','PICKED_UP')) "
            "OR rp.current_load > rp.capacity"
        )
    )
    if bad_load.first() is not None:
        raise RuntimeError("dispatch invariant violated: rider load mismatch")
