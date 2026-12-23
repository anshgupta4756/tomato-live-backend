import asyncio
import time
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from asyncpg.exceptions import DeadlockDetectedError, SerializationError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import Update

from app.core.security import create_access_token
from app.db import session as db_session_module
from app.main import run_dispatch_worker
from app.models.dispatch import DispatchJob, Offer
from app.models.order import Order
from app.models.user import RiderProfile, User
from app.services.dispatch import (
    assert_dispatch_invariants,
    dispatch_wake_event,
    process_one_job,
)
from app.services.locations import record_ping


async def make_actor(
    db_session,
    role: str,
    *,
    lat: float = 0,
    lng: float = 0,
    capacity: int = 2,
) -> User:
    user = User(
        id=uuid4(),
        role=role,
        display_name=f"Test {role}",
        lat=lat,
        lng=lng,
    )
    db_session.add(user)
    await db_session.flush()
    if role == "rider":
        db_session.add(
            RiderProfile(user_id=user.id, capacity=capacity, current_load=0)
        )
        await db_session.flush()
    return user


async def make_order(
    db_session,
    restaurant: User,
    customer: User,
    *,
    status: str = "READY",
    rider: User | None = None,
    with_job: bool = False,
) -> Order:
    order = Order(
        id=uuid4(),
        customer_id=customer.id,
        restaurant_id=restaurant.id,
        rider_id=rider.id if rider else None,
        status=status,
        payment_status="PAID",
        items=[],
        total=Decimal("20.00"),
        delivery_lat=restaurant.lat,
        delivery_lng=restaurant.lng,
    )
    db_session.add(order)
    await db_session.flush()
    if rider is not None:
        await make_offer(db_session, order, rider, status="ACCEPTED")
        profile = await db_session.get(RiderProfile, rider.id)
        profile.current_load += 1
    if with_job:
        db_session.add(DispatchJob(order_id=order.id, status="QUEUED"))
    await db_session.flush()
    return order


async def make_offer(
    db_session,
    order: Order,
    rider: User,
    *,
    status: str = "PENDING",
    expires_in: int = 30,
) -> Offer:
    database_now = await db_session.scalar(select(func.now()))
    offer = Offer(
        id=uuid4(),
        order_id=order.id,
        rider_id=rider.id,
        status=status,
        expires_at=database_now + timedelta(seconds=expires_in),
    )
    db_session.add(offer)
    await db_session.flush()
    return offer


def auth_headers(user: User) -> dict[str, str]:
    token = create_access_token(str(user.id), user.role)
    return {"Authorization": f"Bearer {token}"}


async def make_world(db_session, *, rider_count: int = 0) -> tuple[User, User, list[User]]:
    restaurant = await make_actor(db_session, "restaurant")
    customer = await make_actor(db_session, "customer")
    riders = [await make_actor(db_session, "rider") for _ in range(rider_count)]
    await db_session.commit()
    return restaurant, customer, riders


async def pending_offer_count(db_session, order_id: UUID) -> int:
    return await db_session.scalar(
        select(func.count(Offer.id)).where(
            Offer.order_id == order_id,
            Offer.status == "PENDING",
        )
    )


async def test_ready_transition_enqueues_once_and_repeat_does_not_duplicate(
    client, db_session
):
    restaurant, customer, _ = await make_world(db_session)
    order = await make_order(
        db_session, restaurant, customer, status="ACCEPTED", with_job=False
    )
    await db_session.commit()

    ready = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(restaurant),
        json={"status": "READY"},
    )
    repeated = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(restaurant),
        json={"status": "READY"},
    )

    assert ready.status_code == 200
    assert repeated.status_code == 409
    assert (
        await db_session.scalar(
            select(func.count(DispatchJob.id)).where(DispatchJob.order_id == order.id)
        )
        == 1
    )
    await assert_dispatch_invariants(db_session)


async def test_illegal_ready_transition_creates_no_job(client, db_session):
    restaurant, customer, _ = await make_world(db_session)
    order = await make_order(
        db_session, restaurant, customer, status="PLACED", with_job=False
    )
    await db_session.commit()

    response = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(restaurant),
        json={"status": "READY"},
    )

    assert response.status_code == 409
    assert (
        await db_session.scalar(
            select(func.count(DispatchJob.id)).where(DispatchJob.order_id == order.id)
        )
        == 0
    )
    await assert_dispatch_invariants(db_session)


async def test_dispatch_insert_failure_rolls_back_ready_transition(
    client, db_session
):
    restaurant, customer, _ = await make_world(db_session)
    order = await make_order(
        db_session, restaurant, customer, status="ACCEPTED", with_job=False
    )
    await db_session.commit()
    await db_session.execute(
        text(
            "CREATE OR REPLACE FUNCTION public.fail_dispatch_insert_for_test() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ "
            "BEGIN RAISE EXCEPTION 'forced dispatch insert failure'; END; $$"
        )
    )
    await db_session.execute(
        text(
            "CREATE TRIGGER fail_dispatch_insert_for_test "
            "BEFORE INSERT ON dispatch_jobs FOR EACH ROW "
            "EXECUTE FUNCTION public.fail_dispatch_insert_for_test()"
        )
    )
    await db_session.commit()

    try:
        response = await client.post(
            f"/api/orders/{order.id}/status",
            headers=auth_headers(restaurant),
            json={"status": "READY"},
        )
        await db_session.refresh(order)
        assert response.status_code == 500
        assert order.status == "ACCEPTED"
        assert (
            await db_session.scalar(
                select(func.count(DispatchJob.id)).where(
                    DispatchJob.order_id == order.id
                )
            )
            == 0
        )
    finally:
        await db_session.execute(
            text("DROP TRIGGER IF EXISTS fail_dispatch_insert_for_test ON dispatch_jobs")
        )
        await db_session.execute(
            text("DROP FUNCTION IF EXISTS public.fail_dispatch_insert_for_test()")
        )
        await db_session.commit()
    await assert_dispatch_invariants(db_session)


async def test_offer_indexes_reject_second_live_and_historical_pair(
    db_session,
):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    order = await make_order(db_session, restaurant, customer)
    first = await make_offer(db_session, order, riders[0])
    await db_session.commit()

    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Offer(
                    id=uuid4(),
                    order_id=order.id,
                    rider_id=riders[1].id,
                    status="PENDING",
                    expires_at=first.expires_at,
                )
            )
            await db_session.flush()

    await db_session.execute(
        update(Offer).where(Offer.id == first.id).values(status="EXPIRED")
    )
    await db_session.commit()
    with pytest.raises(IntegrityError):
        async with db_session.begin_nested():
            db_session.add(
                Offer(
                    id=uuid4(),
                    order_id=order.id,
                    rider_id=riders[0].id,
                    status="EXPIRED",
                    expires_at=first.expires_at,
                )
            )
            await db_session.flush()

    await assert_dispatch_invariants(db_session)


async def test_dispatch_selects_nearest_online_rider(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    riders[0].lat, riders[0].lng = 0, 0.002
    riders[1].lat, riders[1].lng = 0, 0.001
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()
    for rider in riders:
        await record_ping(str(rider.id), rider.lat, rider.lng)

    assert await process_one_job()

    offer = await db_session.scalar(
        select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    assert offer.rider_id == riders[1].id
    assert (await db_session.get(Order, order.id)).rider_id is None
    await assert_dispatch_invariants(db_session)


async def test_dispatch_excludes_offline_and_previously_offered_riders(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=3)
    riders[0].lng = 0.0002  # Closest, but never pinged.
    riders[1].lng = 0.0004  # Online, but already offered this order.
    riders[2].lng = 0.001
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await make_offer(db_session, order, riders[1], status="EXPIRED")
    await db_session.commit()
    await record_ping(str(riders[1].id), riders[1].lat, riders[1].lng)
    await record_ping(str(riders[2].id), riders[2].lat, riders[2].lng)

    assert await process_one_job()

    offer = await db_session.scalar(
        select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    assert offer.rider_id == riders[2].id
    await assert_dispatch_invariants(db_session)


async def test_dispatch_excludes_rider_at_current_load_capacity(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    riders[0].lng = 0.0002
    riders[1].lng = 0.001
    existing = await make_order(
        db_session, restaurant, customer, rider=riders[0], status="READY"
    )
    order = await make_order(db_session, restaurant, customer, with_job=True)
    profile = await db_session.get(RiderProfile, riders[0].id)
    profile.capacity = 1
    await db_session.commit()
    await record_ping(str(riders[0].id), riders[0].lat, riders[0].lng)
    await record_ping(str(riders[1].id), riders[1].lat, riders[1].lng)

    assert await process_one_job()

    offer = await db_session.scalar(
        select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    assert offer.rider_id == riders[1].id
    assert existing.rider_id == riders[0].id
    await assert_dispatch_invariants(db_session)


async def test_dispatch_counts_pending_offers_against_capacity(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    riders[0].lng = 0.0002
    riders[1].lng = 0.001
    other_order = await make_order(db_session, restaurant, customer)
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await make_offer(db_session, other_order, riders[0])
    profile = await db_session.get(RiderProfile, riders[0].id)
    profile.capacity = 1
    await db_session.commit()
    await record_ping(str(riders[0].id), riders[0].lat, riders[0].lng)
    await record_ping(str(riders[1].id), riders[1].lat, riders[1].lng)

    assert await process_one_job()

    offer = await db_session.scalar(
        select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    assert offer.rider_id == riders[1].id
    await assert_dispatch_invariants(db_session)


async def test_worker_happy_path_offers_nearest_without_assigning_order(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    riders[0].lng = 0.002
    riders[1].lng = 0.001
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()
    for rider in riders:
        await record_ping(str(rider.id), rider.lat, rider.lng)

    assert await process_one_job()

    offer = await db_session.scalar(
        select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    assert offer.rider_id == riders[1].id
    assert (await db_session.get(Order, order.id)).rider_id is None
    await assert_dispatch_invariants(db_session)


async def test_worker_expiry_moves_to_next_rider_without_repeating(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    riders[0].lng = 0.001
    riders[1].lng = 0.002
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()
    for rider in riders:
        await record_ping(str(rider.id), rider.lat, rider.lng)

    assert await process_one_job()
    first = await db_session.scalar(
        select(Offer).where(Offer.order_id == order.id, Offer.status == "PENDING")
    )
    assert first.rider_id == riders[0].id

    await db_session.execute(
        update(Offer)
        .where(Offer.id == first.id)
        .values(expires_at=func.now() - text("interval '1 second'"))
    )
    await db_session.execute(
        update(DispatchJob)
        .where(DispatchJob.order_id == order.id)
        .values(run_at=func.now())
    )
    await db_session.commit()
    assert await process_one_job()

    offers = (await db_session.scalars(select(Offer).where(Offer.order_id == order.id))).all()
    for offer in offers:
        await db_session.refresh(offer)
    assert {offer.rider_id for offer in offers} == {riders[0].id, riders[1].id}
    assert sum(offer.status == "PENDING" for offer in offers) == 1
    assert sum(offer.status == "EXPIRED" for offer in offers) == 1
    await assert_dispatch_invariants(db_session)


async def test_worker_reschedules_without_riders_then_offers_after_ping(
    db_session, monkeypatch
):
    from app.core.config import get_settings

    monkeypatch.setattr(get_settings(), "DISPATCH_RETRY_SECONDS", 1)
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()

    assert await process_one_job()
    job = await db_session.scalar(
        select(DispatchJob).where(DispatchJob.order_id == order.id)
    )
    assert job.status == "QUEUED"
    assert job.run_at > await db_session.scalar(select(func.now()))

    await record_ping(str(riders[0].id), riders[0].lat, riders[0].lng)
    await db_session.execute(
        update(DispatchJob)
        .where(DispatchJob.id == job.id)
        .values(run_at=func.now())
    )
    await db_session.commit()
    assert await process_one_job()
    assert await pending_offer_count(db_session, order.id) == 1
    await assert_dispatch_invariants(db_session)


async def test_no_rider_backoff_is_exponential_and_capped(db_session):
    restaurant, customer, _ = await make_world(db_session)
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()

    expected_delays = (2, 4, 8, 16, 30)
    for expected_delay in expected_delays:
        assert await process_one_job()
        job = await db_session.scalar(
            select(DispatchJob).where(DispatchJob.order_id == order.id)
        )
        await db_session.refresh(job)
        database_now = await db_session.scalar(select(func.now()))
        delay = job.run_at - database_now
        assert timedelta(seconds=expected_delay - 1) <= delay
        assert delay <= timedelta(seconds=expected_delay + 1)

        await db_session.execute(
            update(DispatchJob)
            .where(DispatchJob.id == job.id)
            .values(run_at=func.now())
        )
        await db_session.commit()


async def test_new_job_is_claimed_before_many_old_no_rider_jobs(db_session):
    restaurant, customer, _ = await make_world(db_session)
    old_orders = [
        await make_order(db_session, restaurant, customer, with_job=True)
        for _ in range(20)
    ]
    await db_session.execute(
        update(DispatchJob)
        .where(DispatchJob.order_id.in_([order.id for order in old_orders]))
        .values(attempts=10, run_at=func.now())
    )
    new_order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()

    assert await process_one_job()

    new_job = await db_session.scalar(
        select(DispatchJob).where(DispatchJob.order_id == new_order.id)
    )
    assert new_job.attempts == 1
    assert new_job.status == "QUEUED"
    old_jobs = (
        await db_session.scalars(
            select(DispatchJob).where(
                DispatchJob.order_id.in_([order.id for order in old_orders])
            )
        )
    ).all()
    assert all(job.attempts == 10 for job in old_jobs)
    assert all(job.status == "QUEUED" for job in old_jobs)


async def test_worker_marks_cancelled_order_job_done_without_offer(db_session):
    restaurant, customer, _ = await make_world(db_session)
    order = await make_order(
        db_session, restaurant, customer, status="CANCELLED", with_job=True
    )
    await db_session.commit()

    assert await process_one_job()

    job = await db_session.scalar(
        select(DispatchJob).where(DispatchJob.order_id == order.id)
    )
    assert job.status == "DONE"
    assert await pending_offer_count(db_session, order.id) == 0
    await assert_dispatch_invariants(db_session)


async def test_worker_reclaims_processing_job_after_lock_timeout(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()
    await record_ping(str(riders[0].id), riders[0].lat, riders[0].lng)
    await db_session.execute(
        update(DispatchJob)
        .where(DispatchJob.order_id == order.id)
        .values(
            status="PROCESSING",
            locked_at=func.now() - text("interval '2 minutes'"),
            attempts=1,
        )
    )
    await db_session.commit()

    assert await process_one_job()
    job = await db_session.scalar(
        select(DispatchJob).where(DispatchJob.order_id == order.id)
    )
    assert job.attempts == 2
    assert job.status == "QUEUED"
    assert await pending_offer_count(db_session, order.id) == 1
    await assert_dispatch_invariants(db_session)


async def test_twenty_workers_claim_one_job_and_create_one_pending_offer(db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    order = await make_order(db_session, restaurant, customer, with_job=True)
    await db_session.commit()
    await record_ping(str(riders[0].id), riders[0].lat, riders[0].lng)

    results = await asyncio.gather(*(process_one_job() for _ in range(20)))

    assert any(results)
    assert await pending_offer_count(db_session, order.id) == 1
    await assert_dispatch_invariants(db_session)


async def test_get_offers_only_returns_own_unexpired_ready_orders(client, db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    active = await make_order(db_session, restaurant, customer)
    expired = await make_order(db_session, restaurant, customer)
    cancelled = await make_order(
        db_session, restaurant, customer, status="CANCELLED"
    )
    await make_offer(db_session, active, riders[0])
    expired_offer = await make_offer(db_session, expired, riders[0])
    await db_session.execute(
        update(Offer)
        .where(Offer.id == expired_offer.id)
        .values(expires_at=func.now() - text("interval '1 second'"))
    )
    await make_offer(db_session, cancelled, riders[0])
    await db_session.commit()

    own = await client.get(
        f"/api/riders/{riders[0].id}/offers",
        headers=auth_headers(riders[0]),
    )
    other = await client.get(
        f"/api/riders/{riders[0].id}/offers",
        headers=auth_headers(riders[1]),
    )

    assert own.status_code == 200
    assert [item["order_id"] for item in own.json()["offers"]] == [str(active.id)]
    assert other.status_code == 403
    await assert_dispatch_invariants(db_session)


async def test_accept_happy_path_and_replay_keep_load_at_one(client, db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    order = await make_order(db_session, restaurant, customer)
    offer = await make_offer(db_session, order, riders[0])
    await db_session.commit()

    accepted = await client.post(
        f"/api/riders/{riders[0].id}/offers/{offer.id}/accept",
        headers=auth_headers(riders[0]),
    )
    replay = await client.post(
        f"/api/riders/{riders[0].id}/offers/{offer.id}/accept",
        headers=auth_headers(riders[0]),
    )
    profile = await db_session.get(RiderProfile, riders[0].id)
    current_order = await db_session.get(Order, order.id)
    current_offer = await db_session.get(Offer, offer.id)
    await db_session.refresh(profile)
    await db_session.refresh(current_order)
    await db_session.refresh(current_offer)

    assert accepted.status_code == replay.status_code == 200
    assert current_order.rider_id == riders[0].id
    assert current_offer.status == "ACCEPTED"
    assert profile.current_load == 1
    await assert_dispatch_invariants(db_session)


async def test_late_accept_changes_nothing_then_worker_offers_next_rider(
    client, db_session
):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    riders[0].lng = 0.001
    riders[1].lng = 0.002
    order = await make_order(db_session, restaurant, customer, with_job=True)
    first = await make_offer(db_session, order, riders[0])
    await db_session.execute(
        update(Offer)
        .where(Offer.id == first.id)
        .values(expires_at=func.now() - text("interval '1 second'"))
    )
    await db_session.execute(
        update(DispatchJob)
        .where(DispatchJob.order_id == order.id)
        .values(run_at=func.now())
    )
    await db_session.commit()
    for rider in riders:
        await record_ping(str(rider.id), rider.lat, rider.lng)

    late = await client.post(
        f"/api/riders/{riders[0].id}/offers/{first.id}/accept",
        headers=auth_headers(riders[0]),
    )
    assert late.status_code == 409
    assert late.json()["error"]["code"] == "OFFER_EXPIRED"
    assert (await db_session.get(Order, order.id)).rider_id is None
    assert (await db_session.get(RiderProfile, riders[0].id)).current_load == 0

    assert await process_one_job()
    next_offer = await db_session.scalar(
        select(Offer).where(
            Offer.order_id == order.id,
            Offer.status == "PENDING",
        )
    )
    assert next_offer.rider_id == riders[1].id
    cannot_accept = await client.post(
        f"/api/riders/{riders[0].id}/offers/{first.id}/accept",
        headers=auth_headers(riders[0]),
    )
    assert cannot_accept.status_code == 409
    await assert_dispatch_invariants(db_session)


async def test_accepting_another_riders_offer_returns_not_found(client, db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    order = await make_order(db_session, restaurant, customer)
    offer = await make_offer(db_session, order, riders[0])
    await db_session.commit()

    response = await client.post(
        f"/api/riders/{riders[1].id}/offers/{offer.id}/accept",
        headers=auth_headers(riders[1]),
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "OFFER_NOT_FOUND"
    await assert_dispatch_invariants(db_session)


async def test_accept_permissions_reject_customer_and_wrong_rider_path(
    client, db_session
):
    restaurant, customer, riders = await make_world(db_session, rider_count=2)
    order = await make_order(db_session, restaurant, customer)
    offer = await make_offer(db_session, order, riders[0])
    await db_session.commit()

    customer_attempt = await client.post(
        f"/api/riders/{riders[0].id}/offers/{offer.id}/accept",
        headers=auth_headers(customer),
    )
    wrong_path = await client.post(
        f"/api/riders/{riders[1].id}/offers/{offer.id}/accept",
        headers=auth_headers(riders[0]),
    )

    assert customer_attempt.status_code == 403
    assert wrong_path.status_code == 403
    await assert_dispatch_invariants(db_session)


async def test_twenty_concurrent_accepts_of_same_offer_are_idempotent(
    client, db_session
):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    order = await make_order(db_session, restaurant, customer)
    offer = await make_offer(db_session, order, riders[0])
    await db_session.commit()

    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/riders/{riders[0].id}/offers/{offer.id}/accept",
                headers=auth_headers(riders[0]),
            )
            for _ in range(20)
        ]
    )

    profile = await db_session.get(RiderProfile, riders[0].id)
    assert all(response.status_code == 200 for response in responses)
    assert profile.current_load == 1
    await assert_dispatch_invariants(db_session)


async def test_accept_retries_deadlock_and_serialization_errors(
    client, db_session, monkeypatch
):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    rider = riders[0]

    for error_type in (DeadlockDetectedError, SerializationError):
        order = await make_order(db_session, restaurant, customer)
        offer = await make_offer(db_session, order, rider)
        await db_session.commit()

        class FailOnceSession(AsyncSession):
            failed = False

            async def execute(self, statement, *args, **kwargs):
                if (
                    not self.failed
                    and isinstance(statement, Update)
                    and statement.table.name == "offers"
                ):
                    self.failed = True
                    raise DBAPIError(
                        "UPDATE offers", {}, self.retry_error_type("retry")
                    )
                return await super().execute(statement, *args, **kwargs)

            retry_error_type = error_type

        monkeypatch.setattr(
            db_session_module,
            "AsyncSessionLocal",
            async_sessionmaker(
                db_session_module.engine,
                expire_on_commit=False,
                class_=FailOnceSession,
            ),
        )
        response = await client.post(
            f"/api/riders/{rider.id}/offers/{offer.id}/accept",
            headers=auth_headers(rider),
        )

        assert response.status_code == 200
        current_offer = await db_session.get(Offer, offer.id)
        await db_session.refresh(current_offer)
        assert current_offer.status == "ACCEPTED"
        await db_session.refresh(await db_session.get(RiderProfile, rider.id))

    profile = await db_session.get(RiderProfile, rider.id)
    await db_session.refresh(profile)
    assert profile.current_load == 2
    await assert_dispatch_invariants(db_session)


async def test_capacity_race_accepts_two_of_six_and_requeues_four(
    client, db_session
):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    rider = riders[0]
    profile = await db_session.get(RiderProfile, rider.id)
    profile.capacity = 2
    orders = []
    offers = []
    for _ in range(6):
        order = await make_order(
            db_session, restaurant, customer, with_job=True
        )
        orders.append(order)
        offers.append(await make_offer(db_session, order, rider))
    await db_session.commit()

    responses = await asyncio.gather(
        *[
            client.post(
                f"/api/riders/{rider.id}/offers/{offer.id}/accept",
                headers=auth_headers(rider),
            )
            for offer in offers
        ]
    )

    successes = [
        response for response in responses if response.status_code == 200
    ]
    refused = [
        response for response in responses if response.status_code == 409
    ]
    assert len(successes) == 2
    assert len(refused) == 4
    assert all(
        response.json()["error"]["code"] == "RIDER_AT_CAPACITY"
        for response in refused
    )
    profile = await db_session.get(RiderProfile, rider.id)
    await db_session.refresh(profile)
    assert profile.current_load == 2

    refused_offer_ids = {
        UUID(response.request.url.path.rsplit("/", 2)[-2])
        for response in refused
    }
    refused_order_ids = {
        offer.order_id
        for offer in offers
        if offer.id in refused_offer_ids
    }
    for order_id in refused_order_ids:
        job = await db_session.scalar(
            select(DispatchJob).where(DispatchJob.order_id == order_id)
        )
        assert job.status == "QUEUED"
        assert job.run_at <= await db_session.scalar(select(func.now()))
    await assert_dispatch_invariants(db_session)


async def test_accept_vs_restaurant_cancel_race_twenty_times(
    client, db_session
):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    rider = riders[0]
    for _ in range(20):
        order = await make_order(db_session, restaurant, customer)
        offer = await make_offer(db_session, order, rider)
        await db_session.commit()

        accept_request = client.post(
            f"/api/riders/{rider.id}/offers/{offer.id}/accept",
            headers=auth_headers(rider),
        )
        cancel_request = client.post(
            f"/api/orders/{order.id}/status",
            headers=auth_headers(restaurant),
            json={"status": "CANCELLED"},
        )
        accepted, cancelled = await asyncio.gather(
            accept_request, cancel_request
        )
        assert cancelled.status_code in (200, 409)
        assert accepted.status_code in (200, 409)

        await db_session.refresh(order)
        await db_session.refresh(
            await db_session.get(RiderProfile, rider.id)
        )
        if order.status == "READY":
            assert accepted.status_code == 200
            assert order.rider_id == rider.id
            profile = await db_session.get(RiderProfile, rider.id)
            assert profile.current_load >= 1
            cancelled_after_accept = await client.post(
                f"/api/orders/{order.id}/status",
                headers=auth_headers(restaurant),
                json={"status": "CANCELLED"},
            )
            assert cancelled_after_accept.status_code == 200
        else:
            assert order.status == "CANCELLED"
        await assert_dispatch_invariants(db_session)
        profile = await db_session.get(RiderProfile, rider.id)
        assert profile.current_load == 0


async def test_capacity_released_once_on_delivery(client, db_session):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    rider = riders[0]
    order = await make_order(
        db_session, restaurant, customer, rider=rider, status="READY"
    )
    await db_session.commit()

    picked = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(rider),
        json={"status": "PICKED_UP"},
    )
    delivered = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(rider),
        json={"status": "DELIVERED"},
    )
    repeated = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(rider),
        json={"status": "DELIVERED"},
    )

    assert picked.status_code == delivered.status_code == 200
    assert repeated.status_code == 409
    assert (await db_session.get(RiderProfile, rider.id)).current_load == 0
    await assert_dispatch_invariants(db_session)


async def test_capacity_released_once_on_cancel_after_assignment(
    client, db_session
):
    restaurant, customer, riders = await make_world(db_session, rider_count=1)
    rider = riders[0]
    order = await make_order(
        db_session, restaurant, customer, rider=rider, status="READY"
    )
    await db_session.commit()

    cancelled = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(restaurant),
        json={"status": "CANCELLED"},
    )
    repeated = await client.post(
        f"/api/orders/{order.id}/status",
        headers=auth_headers(restaurant),
        json={"status": "CANCELLED"},
    )

    assert cancelled.status_code == 200
    assert repeated.status_code == 409
    assert (await db_session.get(RiderProfile, rider.id)).current_load == 0
    await assert_dispatch_invariants(db_session)


@pytest.mark.slow
async def test_dispatch_stress_thirty_riders_one_hundred_orders(
    client, db_session, monkeypatch
):
    from app.core.config import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "DISPATCH_RETRY_SECONDS", 1)
    monkeypatch.setattr(settings, "DISPATCH_POLL_SECONDS", 0.05)
    restaurant, customer, riders = await make_world(
        db_session, rider_count=30
    )
    for rider in riders:
        rider.lat = 28.6139
        rider.lng = 77.2090
        await record_ping(str(rider.id), rider.lat, rider.lng)
    restaurant.lat = 28.6139
    restaurant.lng = 77.2090
    orders = [
        await make_order(db_session, restaurant, customer, with_job=True)
        for _ in range(100)
    ]
    await db_session.commit()
    accepted_order_ids: set[str] = set()
    started = time.monotonic()
    dispatch_wake_event.set()
    workers = [
        asyncio.create_task(run_dispatch_worker())
        for _ in range(4)
    ]

    async def rider_flow(rider: User) -> None:
        headers = auth_headers(rider)
        while (
            len(accepted_order_ids) < len(orders)
            and time.monotonic() - started < 45
        ):
            response = await client.get(
                f"/api/riders/{rider.id}/offers",
                headers=headers,
            )
            assert response.status_code == 200
            offers = response.json()["offers"]
            accepted_responses = await asyncio.gather(
                *[
                    client.post(
                        f"/api/riders/{rider.id}/offers/"
                        f"{offer['offer_id']}/accept",
                        headers=headers,
                    )
                    for offer in offers
                ]
            )
            accepted_order_ids.update(
                accepted.json()["order_id"]
                for accepted in accepted_responses
                if accepted.status_code == 200
            )
            accepted_order_ids_for_rider = [
                accepted.json()["order_id"]
                for accepted in accepted_responses
                if accepted.status_code == 200
            ]
            for accepted in accepted_responses:
                assert accepted.status_code in (200, 409)
            picked_responses = await asyncio.gather(
                *[
                    client.post(
                        f"/api/orders/{order_id}/status",
                        headers=headers,
                        json={"status": "PICKED_UP"},
                    )
                    for order_id in accepted_order_ids_for_rider
                ]
            )
            delivered_responses = await asyncio.gather(
                *[
                    client.post(
                        f"/api/orders/{order_id}/status",
                        headers=headers,
                        json={"status": "DELIVERED"},
                    )
                    for order_id in accepted_order_ids_for_rider
                ]
            )
            assert all(response.status_code == 200 for response in picked_responses)
            assert all(response.status_code == 200 for response in delivered_responses)
            await asyncio.sleep(0.05)

    try:
        await asyncio.gather(*(rider_flow(rider) for rider in riders))
    finally:
        for worker in workers:
            worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        dispatch_wake_event.clear()

    elapsed = time.monotonic() - started
    assert len(accepted_order_ids) >= 60
    assert elapsed < 60
    assert len(accepted_order_ids) == len(set(accepted_order_ids))
    duplicate_assignments = await db_session.execute(
        text(
            "SELECT order_id FROM offers WHERE status='ACCEPTED' "
            "GROUP BY order_id HAVING count(*) > 1"
        )
    )
    assert duplicate_assignments.first() is None
    over_capacity = await db_session.execute(
        text(
            "SELECT user_id FROM rider_profiles "
            "WHERE current_load > capacity"
        )
    )
    assert over_capacity.first() is None
    print(f"STRESS assigned {len(accepted_order_ids)} orders in {elapsed:.2f}s")
    await assert_dispatch_invariants(db_session)
